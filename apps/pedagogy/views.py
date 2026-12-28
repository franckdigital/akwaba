from django.db.models import Avg, Case, Count, IntegerField, Sum, When
from django.http import HttpResponse
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.core import audit
from apps.core.permissions import AKWABA_ADMIN, LEARNER, allowed
from apps.core.viewsets import SCHOOL, BaseModelSerializer, ScopedModelViewSet, make_serializer, scope_queryset
from apps.learners.models import Learner
from apps.subscriptions.services import learner_has_access, require_access

from . import services
from .models import (LEVELS, THEMES, Attempt, AttemptAnswer, Choice, Course, CourseEnrollment, CourseMaterial, ImportJob, MaterialAnswer,
                     MaterialProgress, MaterialQuestion, MaterialReview, Question, Quiz)


# --------------------------------------------------------------------------- cours
import os

FORMATS = {   # type -> (extensions autorisées, taille max en Mo)
    "pdf": ({".pdf"}, 25), "ppt": ({".ppt", ".pptx", ".pps", ".ppsx"}, 50), "word": ({".doc", ".docx", ".odt", ".rtf"}, 25),
    "excel": ({".xls", ".xlsx", ".csv", ".ods"}, 25), "audio": ({".mp3", ".m4a", ".wav", ".ogg", ".aac"}, 60),
    "video": ({".mp4", ".webm", ".mov", ".m4v"}, 300), "image": ({".png", ".jpg", ".jpeg", ".webp", ".gif"}, 10),
    "other": ({".zip", ".txt", ".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg"}, 50),
}


def _done_ids(serializer):
    """Ids des contenus terminés par l'utilisateur courant (mis en cache dans le contexte de sérialisation)."""
    ctx = serializer.context
    if "_done" not in ctx:
        req = ctx.get("request")
        user = getattr(req, "user", None)
        ctx["_done"] = set(MaterialProgress.objects.filter(user=user).values_list("material_id", flat=True)) if user and user.is_authenticated else set()
    return ctx["_done"]


def course_progress(course, done):
    mats = [m for m in course.materials.all() if m.is_published and m.is_required]
    total = len(mats)
    n = sum(1 for m in mats if m.id in done)
    return {"total": total, "done": n, "percent": round(n * 100 / total) if total else 0}


def locked_material_ids(course, done):
    """Ids des contenus verrouillés par le parcours séquentiel : un contenu (obligatoire ou non) reste
    bloqué tant que le contenu obligatoire qui le précède n'est pas terminé. Inactif si `course.sequential` est faux."""
    if not course.sequential:
        return set()
    locked, blocked = set(), False
    for m in course.materials.all():
        if not m.is_published:
            continue
        if blocked:
            locked.add(m.id)
        elif m.is_required and m.id not in done:
            blocked = True
    return locked


def _has_course_access(serializer, user):
    """Accès « cours » de l'apprenant (abonnement actif), mis en cache dans le contexte de sérialisation."""
    ctx = serializer.context
    if "_course_access" not in ctx:
        learner = Learner.objects.filter(user=user).first() if user and user.is_authenticated else None
        ctx["_course_access"] = learner is None or learner_has_access(learner, "courses")
    return ctx["_course_access"]


def _locked_ids(serializer, course):
    """Verrouillage mis en cache (par cours) dans le contexte de sérialisation, comme _done_ids."""
    ctx = serializer.context
    req = ctx.get("request")
    if req and getattr(req.user, "role", None) != LEARNER:
        return set()   # le parcours séquentiel ne s'applique qu'aux apprenants ; le staff prévisualise librement
    if req and not _has_course_access(serializer, req.user):
        return set(course.materials.values_list("id", flat=True))   # abonnement inactif : tout le cours est verrouillé
    key = f"_locked_{course.id}"
    if key not in ctx:
        ctx[key] = locked_material_ids(course, _done_ids(serializer))
    return ctx[key]


class CourseMaterialSerializer(BaseModelSerializer):
    # Cases à cocher par défaut à True dans le modèle : sur un formulaire multipart (upload de fichier), un
    # navigateur/client n'envoie pas les cases non cochées, et DRF traite alors leur absence comme "décochée"
    # (comportement HTML standard), ce qui écraserait silencieusement le défaut du modèle à la création.
    BOOL_DEFAULTS_ON_CREATE = {"is_published": True, "is_required": True, "download_allowed": True}

    file_url = serializers.SerializerMethodField()
    type_label = serializers.CharField(source="get_material_type_display", read_only=True)
    completed = serializers.SerializerMethodField()
    locked = serializers.SerializerMethodField()

    class Meta:
        model = CourseMaterial
        fields = "__all__"
        read_only_fields = ["file_size"]

    def to_internal_value(self, data):
        if self.instance is None:   # création seulement : une mise à jour doit pouvoir décocher explicitement
            try:
                data = data.copy()
            except AttributeError:
                pass
            else:
                for key, default in self.BOOL_DEFAULTS_ON_CREATE.items():
                    if key not in data:
                        data[key] = default
        return super().to_internal_value(data)

    def get_file_url(self, m):
        if not m.file:
            return None
        req = self.context.get("request")
        if req and getattr(req.user, "role", None) == LEARNER and not _has_course_access(self, req.user):
            return None   # abonnement inactif : le contenu n'est pas exposé, pas seulement grisé côté client
        return req.build_absolute_uri(m.file.url) if req else m.file.url

    def get_completed(self, m):
        return m.id in _done_ids(self)

    def get_locked(self, m):
        return m.id in _locked_ids(self, m.course)

    def validate(self, attrs):
        inst = self.instance
        get = lambda k, d="": attrs.get(k, getattr(inst, k, d))
        mtype = get("material_type")
        file, url, text = attrs.get("file", getattr(inst, "file", None)), get("url"), get("text")
        user = self.context["request"].user
        course = attrs.get("course") or getattr(inst, "course", None)
        if course is not None and user.role != AKWABA_ADMIN and course.school_id != user.school_id:
            raise serializers.ValidationError({"course": "Ce cours appartient à la banque centrale Akwaba : il n'est pas modifiable."})
        if mtype == "text" and not text.strip():
            raise serializers.ValidationError({"text": "Saisissez le texte du contenu."})
        if mtype in ("link", "embed") and not url:
            raise serializers.ValidationError({"url": "Saisissez l'adresse (URL)."})
        if mtype in FORMATS and not file and not url:
            raise serializers.ValidationError({"file": "Ajoutez un fichier ou indiquez une adresse (URL)."})
        f = attrs.get("file")
        if f is not None and mtype in FORMATS:
            exts, max_mb = FORMATS[mtype]
            ext = os.path.splitext(f.name)[1].lower()
            if ext not in exts:
                raise serializers.ValidationError({"file": f"Format {ext or 'inconnu'} non accepté pour « {dict(CourseMaterial.TYPES)[mtype]} » : {', '.join(sorted(exts))}."})
            if f.size > max_mb * 1024 * 1024:
                raise serializers.ValidationError({"file": f"Fichier trop lourd ({max_mb} Mo maximum pour ce format)."})
        return attrs

    def _size(self, m):
        m.file_size = m.file.size if m.file else 0
        m.save(update_fields=["file_size"])
        return m

    def create(self, validated):
        return self._size(super().create(validated))

    def update(self, instance, validated):
        return self._size(super().update(instance, validated))


THEME_LABELS = dict(THEMES)
LEVEL_LABELS = dict(LEVELS)


def _enrollments(serializer):
    """Inscriptions de l'utilisateur courant, indexées par cours (cache dans le contexte de sérialisation)."""
    ctx = serializer.context
    if "_enrollments" not in ctx:
        user = getattr(ctx.get("request"), "user", None)
        rows = CourseEnrollment.objects.filter(user=user) if user and user.is_authenticated else []
        ctx["_enrollments"] = {e.course_id: e for e in rows}
    return ctx["_enrollments"]


def course_status(enrollment, progress):
    """Mon apprentissage : terminé (100 %), non commencé (rien ouvert ni terminé) ou en cours."""
    if progress["total"] and progress["percent"] == 100:
        return "completed"
    if not progress["done"] and enrollment.last_material_id is None:
        return "not_started"
    return "in_progress"


def enrollment_payload(course, enrollment, progress):
    return {"id": enrollment.id, "status": course_status(enrollment, progress), "progress_percent": progress["percent"],
            "last_material": enrollment.last_material_id, "last_opened_at": enrollment.last_opened_at}


def _require_course_access(user):
    """Bloque un apprenant sans abonnement actif couvrant les cours (même garde que pour les QCM)."""
    if user.role != LEARNER:
        return
    learner = Learner.objects.filter(user=user).first()
    if learner is not None:
        require_access(learner, "courses")


def touch_enrollment(user, course, material=None):
    """Crée (si besoin) l'inscription au cours et mémorise la dernière leçon ouverte (reprise : « Continuer »)."""
    from django.utils import timezone
    enr, _ = CourseEnrollment.objects.get_or_create(user=user, course=course)
    if material is not None:
        enr.last_material = material
        enr.last_opened_at = timezone.now()
        enr.save(update_fields=["last_material", "last_opened_at", "updated_at"])
    return enr


class CourseSerializer(BaseModelSerializer):
    materials = serializers.SerializerMethodField()
    cover_url = serializers.SerializerMethodField()
    materials_count = serializers.SerializerMethodField()
    formats = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()
    is_global = serializers.SerializerMethodField()
    category_name = serializers.SerializerMethodField()
    level_label = serializers.SerializerMethodField()
    total_duration_minutes = serializers.SerializerMethodField()
    total_students = serializers.SerializerMethodField()
    average_rating = serializers.SerializerMethodField()
    reviews_count = serializers.SerializerMethodField()
    reviews = serializers.SerializerMethodField()
    enrollment = serializers.SerializerMethodField()

    class Meta:
        model = Course
        fields = "__all__"

    def _visible(self, c):
        req = self.context.get("request")
        mats = list(c.materials.all())
        return mats if (req and req.user.role != LEARNER) else [m for m in mats if m.is_published]

    def get_materials(self, c):
        if self.context.get("no_materials"):
            return []
        return CourseMaterialSerializer(self._visible(c), many=True, context=self.context).data

    def get_cover_url(self, c):
        if not c.cover:
            return None
        req = self.context.get("request")
        return req.build_absolute_uri(c.cover.url) if req else c.cover.url

    def get_materials_count(self, c):
        return len(self._visible(c))

    def get_formats(self, c):
        return sorted({m.material_type for m in self._visible(c)})

    def get_progress(self, c):
        return course_progress(c, _done_ids(self))

    def get_is_global(self, c):
        return c.school_id is None

    def get_category_name(self, c):
        return THEME_LABELS.get(c.theme, c.theme)

    def get_level_label(self, c):
        return LEVEL_LABELS.get(c.level, c.level)

    def get_total_duration_minutes(self, c):
        total = sum(m.duration_minutes for m in self._visible(c))
        return total or c.duration_minutes

    def get_total_students(self, c):
        return len(c.enrollments.all())

    def _reviews(self, c):
        return [r for m in c.materials.all() for r in m.reviews.all()]

    def get_average_rating(self, c):
        rows = self._reviews(c)
        return round(sum(r.rating for r in rows) / len(rows), 2) if rows else 0

    def get_reviews_count(self, c):
        return len(self._reviews(c))

    def get_reviews(self, c):
        """Avis des apprenants (fiche du cours uniquement) : notes laissées sur les leçons, du plus récent au plus ancien."""
        if self.context.get("with_reviews") is not True:
            return []
        rows = sorted(((r, m) for m in c.materials.all() for r in m.reviews.all()), key=lambda x: x[0].updated_at, reverse=True)
        return [{"id": r.id, "user_name": r.user.get_full_name() or r.user.email, "rating": r.rating, "comment": r.comment,
                 "lesson_title": m.title, "created_at": r.updated_at} for r, m in rows]

    def get_enrollment(self, c):
        enr = _enrollments(self).get(c.id)
        return enrollment_payload(c, enr, self.get_progress(c)) if enr else None


class CourseViewSet(ScopedModelViewSet):
    resource = "courses"
    queryset = Course.objects.prefetch_related("materials", "materials__reviews", "materials__reviews__user", "enrollments")
    serializer_class = CourseSerializer
    include_global = True
    learner_lookup = SCHOOL
    instructor_lookup = SCHOOL
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    action_verbs = {"reorder": "change", "cover": "change", "duplicate": "create", "enroll": "view", "my_learning": "view"}
    filterset_fields = ["training", "theme", "kind", "level", "is_published"]
    search_fields = ["title", "summary", "content"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.user.role == LEARNER:
            qs = qs.filter(is_published=True)
            from apps.admissions.services import visible_courses
            from apps.learners.models import Learner
            learner = Learner.objects.filter(user=self.request.user).first()
            if learner is not None and learner.quote_id:
                qs = qs.filter(pk__in=visible_courses(learner).values_list("pk", flat=True))
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if self.action in ("list", "my_learning"):
            ctx["no_materials"] = self.request.query_params.get("with_materials") not in ("1", "true")
        if self.action == "retrieve":
            ctx["with_reviews"] = True
        return ctx

    def _guard_global(self, instance):
        if instance.school_id is None and self.request.user.role != AKWABA_ADMIN:
            raise PermissionDenied("Cours de la banque centrale Akwaba : modification réservée à Akwaba.")

    def perform_update(self, serializer):
        self._guard_global(serializer.instance)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._guard_global(instance)
        super().perform_destroy(instance)

    @action(detail=True, methods=["post"])
    def reorder(self, request, pk=None):
        """Body : {"order": [id_contenu, ...]} -> ordre d'affichage des contenus."""
        course = self.get_object()
        self._guard_global(course)
        ids = request.data.get("order") or []
        valid = set(course.materials.values_list("id", flat=True))
        for pos, mid in enumerate(i for i in ids if i in valid):
            CourseMaterial.objects.filter(pk=mid).update(order=pos)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["post", "delete"], parser_classes=[MultiPartParser])
    def cover(self, request, pk=None):
        course = self.get_object()
        self._guard_global(course)
        if request.method == "DELETE":
            course.cover.delete(save=True)
        else:
            f = request.FILES.get("cover")
            if not f or not (f.content_type or "").startswith("image/"):
                return Response({"cover": "Fichier image requis."}, status=400)
            if f.size > 5 * 1024 * 1024:
                return Response({"cover": "Image trop lourde (5 Mo max)."}, status=400)
            course.cover = f
            course.save()
        return Response(self.get_serializer(course).data)

    @action(detail=True, methods=["post"])
    def duplicate(self, request, pk=None):
        """Copie le cours (et les liens/textes ; les fichiers sont partagés) dans l'auto-école de l'utilisateur."""
        src = self.get_object()
        school = request.user.school if request.user.role != AKWABA_ADMIN else src.school
        copy = Course.objects.create(school=school, training=src.training, kind=src.kind, theme=src.theme, title=f"{src.title} (copie)",
                                     summary=src.summary, content=src.content, duration_minutes=src.duration_minutes, order=src.order,
                                     level=src.level, language=src.language, objectives=src.objectives, requirements=src.requirements,
                                     certificate_enabled=src.certificate_enabled, sequential=src.sequential, is_published=False)
        for m in src.materials.all():
            CourseMaterial.objects.create(course=copy, section=m.section, material_type=m.material_type, title=m.title, description=m.description, file=m.file,
                                          file_size=m.file_size, url=m.url, text=m.text, order=m.order, duration_minutes=m.duration_minutes,
                                          is_required=m.is_required, download_allowed=m.download_allowed, is_published=m.is_published)
        return Response(self.get_serializer(copy).data, status=201)

    @action(detail=True, methods=["post"])
    def enroll(self, request, pk=None):
        """« Suivre ce cours » : crée l'inscription (idempotent) et renvoie le cours avec sa progression."""
        _require_course_access(request.user)
        course = self.get_object()
        touch_enrollment(request.user, course)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=False, methods=["get"], url_path="my-learning")
    def my_learning(self, request):
        """« Mon apprentissage » : les cours suivis par l'utilisateur, avec statut et progression."""
        done = set(MaterialProgress.objects.filter(user=request.user).values_list("material_id", flat=True))
        rows = []
        visible = self.get_queryset()
        for enr in CourseEnrollment.objects.filter(user=request.user, course__in=visible).select_related("course").order_by("-last_opened_at", "-created_at"):
            c = enr.course
            progress = course_progress(c, done)
            rows.append({**enrollment_payload(c, enr, progress), "course": c.id, "course_title": c.title, "course_subtitle": c.summary,
                         "course_thumbnail": request.build_absolute_uri(c.cover.url) if c.cover else None, "theme": c.theme, "category_name": THEME_LABELS.get(c.theme, c.theme),
                         "progress": progress})
        return Response(rows)


class MaterialViewSet(ScopedModelViewSet):
    resource = "courses"
    queryset = CourseMaterial.objects.select_related("course")
    serializer_class = CourseMaterialSerializer
    school_lookup = "course__school"
    include_global = True
    learner_lookup = SCHOOL
    instructor_lookup = SCHOOL
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    action_verbs = {"complete": "view", "open": "view", "review": "view", "questions": "view", "answer": "view"}
    filterset_fields = ["course", "material_type"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.user.role == LEARNER:
            qs = qs.filter(is_published=True, course__is_published=True)
            from apps.admissions.services import visible_courses
            learner = Learner.objects.filter(user=self.request.user).first()
            if learner is not None and learner.quote_id:   # §5.3 : contenu selon l'offre retenue
                qs = qs.filter(course_id__in=visible_courses(learner).values_list("pk", flat=True))
        return qs

    def _guard_global(self, instance):
        if instance.course.school_id is None and self.request.user.role != AKWABA_ADMIN:
            raise PermissionDenied("Contenu de la banque centrale Akwaba : modification réservée à Akwaba.")

    def perform_update(self, serializer):
        self._guard_global(serializer.instance)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._guard_global(instance)
        super().perform_destroy(instance)

    @action(detail=True, methods=["post", "delete"])
    def complete(self, request, pk=None):
        """POST : marque le contenu comme terminé ; DELETE : le remet « à faire ». Renvoie la progression du cours."""
        m = self.get_object()
        if request.method == "POST":
            _require_course_access(request.user)
            done = set(MaterialProgress.objects.filter(user=request.user).values_list("material_id", flat=True))
            if request.user.role == LEARNER and m.id in locked_material_ids(m.course, done):
                raise PermissionDenied("Ce contenu est verrouillé : terminez d'abord les contenus précédents du parcours.")
            MaterialProgress.objects.get_or_create(user=request.user, material=m)
            touch_enrollment(request.user, m.course)
        else:
            MaterialProgress.objects.filter(user=request.user, material=m).delete()
        done = set(MaterialProgress.objects.filter(user=request.user).values_list("material_id", flat=True))
        return Response({"material": m.id, "completed": m.id in done, "progress": course_progress(m.course, done)})

    def _guard_locked(self, request, m):
        if request.user.role == LEARNER:
            done = set(MaterialProgress.objects.filter(user=request.user).values_list("material_id", flat=True))
            if m.id in locked_material_ids(m.course, done):
                raise PermissionDenied("Ce contenu est verrouillé : terminez d'abord les contenus précédents du parcours.")

    @action(detail=True, methods=["post"])
    def open(self, request, pk=None):
        """Ouverture d'une leçon : mémorise la reprise (« Continuer l'apprentissage ») et inscrit au cours."""
        m = self.get_object()
        _require_course_access(request.user)
        self._guard_locked(request, m)
        enr = touch_enrollment(request.user, m.course, m)
        return Response({"course": m.course_id, "last_material": enr.last_material_id})

    @action(detail=True, methods=["get", "post"])
    def review(self, request, pk=None):
        """GET : ma note sur cette leçon ; POST {rating 1-5, comment} : la crée ou la modifie."""
        m = self.get_object()
        if request.method == "POST":
            try:
                rating = int(request.data.get("rating"))
            except (TypeError, ValueError):
                rating = 0
            if not 1 <= rating <= 5:
                raise serializers.ValidationError({"rating": "Note entre 1 et 5."})
            MaterialReview.objects.update_or_create(user=request.user, material=m, defaults={
                "rating": rating, "comment": request.data.get("comment", "")})
        r = MaterialReview.objects.filter(user=request.user, material=m).first()
        return Response({"id": r.id, "rating": r.rating, "comment": r.comment, "updated_at": r.updated_at} if r else {})

    @action(detail=True, methods=["get", "post"])
    def questions(self, request, pk=None):
        """Questions & Réponses de la leçon. POST {title, body} : poser une question."""
        m = self.get_object()
        if request.method == "POST":
            title, body = (request.data.get("title") or "").strip(), (request.data.get("body") or "").strip()
            if not title or not body:
                raise serializers.ValidationError({"detail": "Titre et détail de la question requis."})
            MaterialQuestion.objects.create(material=m, author=request.user, title=title, body=body)
        qs = m.questions.select_related("author").prefetch_related("answers__author")
        return Response([{
            "id": q.id, "title": q.title, "body": q.body, "author_name": q.author.get_full_name() or q.author.email, "created_at": q.created_at,
            "answers": [{"id": a.id, "body": a.body, "author_name": a.author.get_full_name() or a.author.email,
                         "is_instructor_answer": a.is_instructor_answer, "created_at": a.created_at} for a in q.answers.all()],
        } for q in qs])

    @action(detail=True, methods=["post"])
    def answer(self, request, pk=None):
        """POST {question, body} : répondre à une question de la leçon (badge « Formateur » pour le staff/moniteur)."""
        m = self.get_object()
        q = m.questions.filter(pk=request.data.get("question")).first()
        body = (request.data.get("body") or "").strip()
        if q is None or not body:
            raise serializers.ValidationError({"detail": "Question et réponse requises."})
        MaterialAnswer.objects.create(question=q, author=request.user, body=body, is_instructor_answer=request.user.role != LEARNER)
        return Response({"question": q.id}, status=201)


# --------------------------------------------------------------------------- questions
class ChoiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Choice
        fields = ["id", "label", "text", "is_correct", "order"]


class QuestionSerializer(BaseModelSerializer):
    choices = ChoiceSerializer(many=True)

    class Meta:
        model = Question
        fields = "__all__"
        validators = []  # unicité (école, code) vérifiée dans validate() : l'école est déduite de l'utilisateur

    def validate(self, attrs):
        request = self.context.get("request")
        if "code" in attrs or self.instance is None:
            if self.instance is not None:
                school_id = self.instance.school_id
            elif attrs.get("school") is not None:
                school_id = attrs["school"].id
            else:
                school_id = getattr(request.user, "school_id", None) if request else None
            dup = Question.objects.filter(school_id=school_id, code=attrs.get("code", getattr(self.instance, "code", "")))
            if self.instance is not None:
                dup = dup.exclude(pk=self.instance.pk)
            if dup.exists():
                raise serializers.ValidationError({"code": "Ce code existe déjà dans votre banque de questions."})
        qtype = attrs.get("qtype", getattr(self.instance, "qtype", Question.SINGLE))
        choices = attrs.get("choices")
        if choices is None:
            return attrs
        good = [c for c in choices if c.get("is_correct")]
        if qtype == Question.TF:
            if len(choices) != 2 or len(good) != 1:
                raise serializers.ValidationError({"choices": "Vrai/Faux : deux propositions dont une seule correcte."})
        elif qtype == Question.SINGLE:
            if len(choices) < 2 or len(good) != 1:
                raise serializers.ValidationError({"choices": "Réponse unique : au moins 2 propositions, une seule correcte."})
        else:
            if len(choices) < 2 or len(good) < 1:
                raise serializers.ValidationError({"choices": "Choix multiple : au moins 2 propositions dont 1 correcte."})
        return attrs

    def _save_choices(self, question, choices):
        question.choices.all().delete()
        Choice.objects.bulk_create([Choice(question=question, order=i, **c) for i, c in enumerate(
            [{k: v for k, v in c.items() if k not in ("id", "order")} for c in choices])])

    def create(self, validated):
        choices = validated.pop("choices", [])
        q = super().create(validated)
        self._save_choices(q, choices)
        return q

    def update(self, instance, validated):
        choices = validated.pop("choices", None)
        q = super().update(instance, validated)
        if choices is not None:
            self._save_choices(q, choices)
        return q


class QuestionViewSet(ScopedModelViewSet):
    resource = "questions"
    queryset = Question.objects.prefetch_related("choices")
    serializer_class = QuestionSerializer
    include_global = True
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    action_verbs = {"import_excel": "create", "import_template": "view", "export": "export", "bulk": "change",
                    "analytics": "view", "stats": "view", "image": "change"}
    filterset_fields = ["category", "theme", "difficulty", "qtype", "is_active", "school"]
    search_fields = ["code", "text", "subtheme"]

    def _guard_global(self, instance):
        if instance.school_id is None and self.request.user.role != AKWABA_ADMIN:
            raise PermissionDenied("Question de la banque centrale : modification réservée à Akwaba.")

    def perform_update(self, serializer):
        self._guard_global(serializer.instance)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._guard_global(instance)
        super().perform_destroy(instance)

    # ---- actions groupées : supprimer / activer / désactiver / dupliquer
    @action(detail=False, methods=["post"])
    def bulk(self, request):
        act = request.data.get("action")
        ids = request.data.get("ids") or []
        if act not in ("delete", "activate", "deactivate", "duplicate") or not ids:
            return Response({"detail": "Action ou sélection invalide."}, status=400)
        if act == "delete" and not allowed(request.user, "questions", "delete"):
            raise PermissionDenied("Suppression non autorisée.")
        if act == "duplicate" and not allowed(request.user, "questions", "create"):
            raise PermissionDenied("Création non autorisée.")
        qs = self.get_queryset().filter(pk__in=ids)
        if request.user.role != AKWABA_ADMIN:
            qs = qs.filter(school=request.user.school)  # la banque centrale n'est modifiable que par Akwaba
        n = 0
        if act == "delete":
            n = qs.count()
            audit.log(request, "bulk_delete_questions", model="pedagogy.Question", new={"ids": list(qs.values_list("id", flat=True))})
            qs.delete()
        elif act in ("activate", "deactivate"):
            n = qs.update(is_active=(act == "activate"))
            audit.log(request, "bulk_" + act + "_questions", model="pedagogy.Question", new={"count": n})
        else:
            for q in qs.prefetch_related("choices"):
                base, i = q.code + "-COPIE", 1
                code = base
                while Question.objects.filter(school=q.school, code=code).exists():
                    i += 1
                    code = base + str(i)
                copy = Question.objects.create(school=q.school, code=code, category=q.category, theme=q.theme, subtheme=q.subtheme,
                                               difficulty=q.difficulty, qtype=q.qtype, text=q.text, explanation=q.explanation,
                                               is_active=False)
                Choice.objects.bulk_create([Choice(question=copy, label=c.label, text=c.text, is_correct=c.is_correct, order=c.order)
                                            for c in q.choices.all()])
                n += 1
        return Response({"action": act, "count": n})

    # ---- export de la banque au format d'import (ré-importable)
    @action(detail=False, methods=["get"])
    def export(self, request):
        from openpyxl import Workbook
        labels = dict(THEMES)
        types = dict(Question.TYPES)
        diffs = {"easy": "Facile", "medium": "Moyen", "hard": "Difficile"}
        wb = Workbook()
        ws = wb.active
        ws.title = "Questions"
        ws.append(services.COLUMNS + services.OPTIONAL_COLUMNS)
        for q in self.filter_queryset(self.get_queryset()).prefetch_related("choices"):
            ch = list(q.choices.all())
            opts = ["", "", "", ""]
            good = []
            if q.qtype == Question.TF:
                good = ["Vrai" if c.text.lower().startswith("v") else "Faux" for c in ch if c.is_correct][:1]
            else:
                for i, c in enumerate(ch[:4]):
                    opts[i] = c.text
                    if c.is_correct:
                        good.append("ABCD"[i])
            ws.append([q.code, q.category, labels.get(q.theme, q.theme), types[q.qtype], q.text, *opts, ",".join(good), q.explanation,
                       q.subtheme, diffs.get(q.difficulty, "Moyen")])
        resp = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="banque_questions.xlsx"'
        wb.save(resp)
        audit.log(request, "export_questions", model="pedagogy.Question")
        return resp

    @action(detail=True, methods=["get"])
    def stats(self, request, pk=None):
        q = self.get_object()
        agg = AttemptAnswer.objects.filter(question=q, answered=True).aggregate(
            n=Count("id"), ok=Sum(Case(When(is_correct=True, then=1), default=0, output_field=IntegerField())))
        n, ok = agg["n"] or 0, agg["ok"] or 0
        return Response({"answered": n, "correct": ok, "success_rate": round(ok * 100 / n, 1) if n else None,
                         "quizzes": q.quizzes.count()})

    @action(detail=True, methods=["post", "delete"], parser_classes=[MultiPartParser])
    def image(self, request, pk=None):
        q = self.get_object()
        self._guard_global(q)
        if request.method == "DELETE":
            q.image.delete(save=True)
        else:
            f = request.FILES.get("image")
            if not f or not (f.content_type or "").startswith("image/"):
                return Response({"image": "Fichier image requis."}, status=400)
            if f.size > 5 * 1024 * 1024:
                return Response({"image": "Image trop lourde (5 Mo max)."}, status=400)
            q.image = f
            q.save()
        return Response(self.get_serializer(q).data)

    @action(detail=False, methods=["get"])
    def analytics(self, request):
        """Vue d'ensemble de la banque + difficulté réelle des questions (taux de réussite observé)."""
        qs = self.get_queryset()

        def group(field):
            return {r[field]: r["c"] for r in qs.values(field).annotate(c=Count("id"))}
        ans = AttemptAnswer.objects.filter(answered=True, question__in=qs)
        rows = list(ans.values("question", "question__code", "question__text", "question__theme").annotate(
            n=Count("id"), ok=Sum(Case(When(is_correct=True, then=1), default=0, output_field=IntegerField()))))
        for r in rows:
            r["rate"] = round(r["ok"] * 100 / r["n"], 1)
        rated = [r for r in rows if r["n"] >= 3]
        by_theme = {}
        for r in rows:
            t = by_theme.setdefault(r["question__theme"], [0, 0])
            t[0] += r["n"]
            t[1] += r["ok"]
        labels = dict(THEMES)
        return Response({
            "total": qs.count(), "active": qs.filter(is_active=True).count(), "central": qs.filter(school__isnull=True).count(),
            "by_theme": group("theme"), "by_type": group("qtype"), "by_difficulty": group("difficulty"), "by_category": group("category"),
            "never_answered": qs.exclude(id__in=[r["question"] for r in rows]).count(),
            "theme_success": [{"theme": k, "label": labels.get(k, k), "answered": v[0], "rate": round(v[1] * 100 / v[0], 1)}
                              for k, v in by_theme.items()],
            "hardest": sorted(rated, key=lambda r: r["rate"])[:10],
            "easiest": sorted(rated, key=lambda r: -r["rate"])[:10],
        })

    @action(detail=False, methods=["get"], url_path="import-template")
    def import_template(self, request):
        resp = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        blank = str(request.query_params.get("blank", "")).lower() in ("1", "true", "yes")
        resp["Content-Disposition"] = 'attachment; filename="%s"' % ("modele_vide_import_qcm.xlsx" if blank else "modele_import_qcm.xlsx")
        services.build_template(blank=blank).save(resp)
        return resp

    @action(detail=False, methods=["post"], url_path="import", parser_classes=[MultiPartParser])
    def import_excel(self, request):
        """Analyse (dry_run=true, défaut) ou importe (dry_run=false) un fichier Excel de questions."""
        f = request.FILES.get("file")
        if not f:
            return Response({"file": "Fichier requis."}, status=400)
        commit = str(request.data.get("dry_run", "true")).lower() in ("false", "0", "no")
        update = str(request.data.get("update_existing", "false")).lower() in ("true", "1", "yes")
        school = request.user.school
        if request.user.role == AKWABA_ADMIN:
            school = None
            if request.data.get("school"):
                from apps.schools.models import School
                school = School.objects.filter(pk=request.data["school"]).first()
        quiz = None
        if request.data.get("quiz"):
            quiz = Quiz.objects.filter(pk=request.data["quiz"]).first()
            if quiz is None or (request.user.role != AKWABA_ADMIN and quiz.school_id != request.user.school_id):
                return Response({"quiz": "Questionnaire introuvable."}, status=400)
            if request.user.role == AKWABA_ADMIN:
                school = quiz.school
        title = (request.data.get("new_quiz_title") or "").strip()
        if quiz and title:
            return Response({"detail": "Choisissez un questionnaire existant OU un nouveau titre."}, status=400)
        job = services.import_questions(f, school, request.user, f.name, commit, quiz=quiz, update_existing=update, new_quiz_title=title,
                                        images=services.collect_images(request.FILES.getlist("images")))
        audit.log(request, "import_questions" if commit else "analyse_import", job, new={
            "total": job.total, "valid": job.valid, "errors": job.error_count, "quiz": getattr(job.quiz, "id", None)},
            school_id=getattr(school, "id", None))
        return Response(ImportJobSerializer(job).data, status=201)


class ImportJobSerializer(serializers.ModelSerializer):
    errors = serializers.SerializerMethodField()
    summary = serializers.SerializerMethodField()
    quiz_title = serializers.CharField(source="quiz.title", read_only=True, default=None)
    user_name = serializers.CharField(source="user.get_full_name", read_only=True, default=None)

    class Meta:
        model = ImportJob
        fields = ["id", "filename", "quiz", "quiz_title", "user_name", "update_existing", "dry_run", "total", "valid", "imported",
                  "updated", "duplicates", "error_count", "errors", "preview", "summary", "created_at"]

    def get_errors(self, job):
        return [{k: v for k, v in e.items() if k != "data"} for e in job.errors[:200]]

    def get_summary(self, job):
        return f"{job.total} questions analysées — {job.valid} valides — {job.error_count} erreurs"


class ImportJobViewSet(ScopedModelViewSet):
    resource = "imports"
    queryset = ImportJob.objects.all()
    serializer_class = ImportJobSerializer
    http_method_names = ["get", "head", "options"]
    action_verbs = {"errors": "view"}
    filterset_fields = ["dry_run", "quiz"]

    @action(detail=True, methods=["get"])
    def errors(self, request, pk=None):
        job = self.get_object()
        resp = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="erreurs_import_{job.pk}.xlsx"'
        services.errors_workbook(job).save(resp)
        return resp


# --------------------------------------------------------------------------- questionnaires
class QuizSerializer(BaseModelSerializer):
    question_count = serializers.SerializerMethodField()

    class Meta:
        model = Quiz
        fields = "__all__"
        read_only_fields = ["is_exam"]

    def get_question_count(self, quiz):
        if quiz.mode == Quiz.MANUAL:
            return quiz.questions.count()
        return quiz.num_questions

    def validate_pass_threshold(self, v):
        if not 1 <= v <= 100:
            raise serializers.ValidationError("Seuil entre 1 et 100.")
        return v


class QuizAdminActions:
    """Gestion des questionnaires / examens (composition, aperçu, duplication, statistiques).

    Toutes ces actions exigent le droit « change » : elles exposent les bonnes réponses,
    donc jamais accessibles aux apprenants.
    """

    def _scoped_questions(self, ids):
        qs = Question.objects.filter(pk__in=ids)
        u = self.request.user
        if u.role != AKWABA_ADMIN:
            qs = qs.filter(school=u.school) | qs.filter(school__isnull=True)
        return qs

    @action(detail=True, methods=["post"])
    def compose(self, request, pk=None):
        """Ajoute / retire / remplace les questions d'un questionnaire (mode manuel)."""
        quiz = self.get_object()
        if quiz.school_id is None and request.user.role != AKWABA_ADMIN:
            raise PermissionDenied("Questionnaire central : modification réservée à Akwaba.")
        d = request.data
        if d.get("set") is not None:
            quiz.questions.set(self._scoped_questions(d["set"]))
        if d.get("add"):
            quiz.questions.add(*self._scoped_questions(d["add"]))
        if d.get("remove"):
            quiz.questions.remove(*d["remove"])
        quiz.mode = Quiz.MANUAL
        quiz.num_questions = quiz.questions.count()
        quiz.save(update_fields=["mode", "num_questions", "updated_at"])
        audit.log(request, "compose_quiz", quiz, new={"questions": quiz.num_questions})
        return Response({"question_count": quiz.num_questions})

    @action(detail=True, methods=["get"])
    def questions(self, request, pk=None):
        quiz = self.get_object()
        if quiz.mode == Quiz.MANUAL:
            qs = quiz.questions.prefetch_related("choices")
        else:  # aperçu du réservoir de tirage
            qs = services.question_pool(quiz, quiz.school or request.user.school).prefetch_related("choices")
        return Response({"mode": quiz.mode, "count": qs.count(), "questions": QuestionSerializer(qs[:500], many=True).data})

    @action(detail=True, methods=["post"])
    def duplicate(self, request, pk=None):
        quiz = self.get_object()
        qs = list(quiz.questions.all())
        quiz.pk = None
        quiz.title = quiz.title + " (copie)"
        quiz.is_published = False
        quiz.save()
        quiz.questions.set(qs)
        audit.log(request, "duplicate_quiz", quiz)
        return Response(self.get_serializer(quiz).data, status=201)

    @action(detail=True, methods=["get"])
    def stats(self, request, pk=None):
        quiz = self.get_object()
        done = Attempt.objects.filter(quiz=quiz).exclude(status=Attempt.IN_PROGRESS)
        n = done.count()
        per_q = list(AttemptAnswer.objects.filter(attempt__in=done, answered=True).values("question", "question__code", "question__text")
                     .annotate(n=Count("id"), ok=Sum(Case(When(is_correct=True, then=1), default=0, output_field=IntegerField()))))
        for r in per_q:
            r["rate"] = round(r["ok"] * 100 / r["n"], 1)
        avg = done.aggregate(a=Avg("percent"), d=Avg("duration_seconds"))
        return Response({
            "attempts": n, "learners": done.values("learner").distinct().count(),
            "average_percent": round(float(avg["a"] or 0), 1), "average_duration_seconds": int(avg["d"] or 0),
            "pass_rate": round(done.filter(passed=True).count() * 100 / n, 1) if n else 0,
            "hardest": sorted(per_q, key=lambda r: r["rate"])[:5],
        })


class QuizViewSet(QuizAdminActions, ScopedModelViewSet):
    resource = "quizzes"
    queryset = Quiz.objects.filter(is_exam=False)
    serializer_class = QuizSerializer
    include_global = True
    learner_lookup = SCHOOL
    instructor_lookup = SCHOOL
    action_verbs = {"start": "view", "compose": "change", "questions": "change", "duplicate": "create", "stats": "change"}
    filterset_fields = ["category", "mode", "training", "is_published", "school"]
    search_fields = ["title"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.user.role == LEARNER:
            u = self.request.user
            qs = qs.filter(is_published=True, category=getattr(getattr(u, "learner_profile", None), "category", "B"))
        return qs

    def before_create(self, serializer, kwargs):
        serializer.validated_data["is_exam"] = False

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        quiz = self.get_object()
        learner = Learner.objects.filter(user=request.user).first()
        if request.user.role != LEARNER or learner is None:
            raise PermissionDenied("Réservé aux apprenants.")
        attempt = services.start_attempt(quiz, learner)
        return Response(AttemptViewSet.detail_payload(attempt), status=201)


# --------------------------------------------------------------------------- tentatives
class AttemptViewSet(ScopedModelViewSet):
    resource = "attempts"
    queryset = Attempt.objects.select_related("quiz", "learner")
    serializer_class = serializers.Serializer
    org_lookup = "learner__organization"
    learner_lookup = "learner__user"
    instructor_lookup = "learner__lessons__instructor__user"
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"answer": "change", "finish": "change", "review": "view", "progress": "view", "reset": "delete"}
    filterset_fields = ["quiz", "learner", "status", "passed", "is_exam"]
    search_fields = ["learner__last_name", "learner__first_name", "learner__matricule", "quiz__title"]
    ordering_fields = ["started_at", "percent"]

    @staticmethod
    def detail_payload(attempt):
        attempt = Attempt.objects.select_related("quiz").get(pk=attempt.pk)
        data = services.attempt_summary(attempt)
        data["duration_limit_minutes"] = attempt.quiz.duration_minutes
        data["show_corrections"] = attempt.quiz.show_corrections
        if attempt.status == Attempt.IN_PROGRESS:
            data["questions"] = services.attempt_questions(attempt)
        else:
            data["review"] = services.attempt_review(attempt)
        return data

    def list(self, request, *args, **kwargs):
        qs = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(qs)
        rows = [services.attempt_summary(a) | {"learner": a.learner_id, "learner_name": a.learner.full_name}
                for a in (page if page is not None else qs)]
        return self.get_paginated_response(rows) if page is not None else Response(rows)

    def retrieve(self, request, *args, **kwargs):
        return Response(self.detail_payload(self.get_object()))

    def _own_attempt(self):
        attempt = self.get_object()
        if attempt.learner.user_id != self.request.user.id:
            raise PermissionDenied("Cette tentative ne vous appartient pas.")
        return attempt

    @action(detail=True, methods=["post"])
    def answer(self, request, pk=None):
        attempt = self._own_attempt()
        ans = services.answer_question(attempt, request.data.get("question"), request.data.get("choices") or [])
        if attempt.quiz.show_corrections:
            return Response(services.correction_payload(ans))
        return Response({"question": ans.question_id, "answered": True})

    @action(detail=True, methods=["post"])
    def finish(self, request, pk=None):
        attempt = self._own_attempt()
        attempt = services.finish_attempt(attempt)
        return Response(self.detail_payload(attempt))

    @action(detail=True, methods=["get"])
    def review(self, request, pk=None):
        attempt = self.get_object()
        if attempt.status == Attempt.IN_PROGRESS:
            raise PermissionDenied("Tentative en cours.")
        return Response(self.detail_payload(attempt))

    @action(detail=False, methods=["get"])
    def progress(self, request):
        learner = Learner.objects.filter(user=request.user).first()
        if not learner:
            return Response({"detail": "Aucun dossier apprenant."}, status=404)
        return Response(services.learner_progress(learner))


def _reset_attempt(self, request, pk=None):
    """Supprime une tentative pour permettre à l'apprenant de la repasser (action tracée dans l'audit)."""
    attempt = self.get_object()
    if hasattr(attempt, "certificate"):
        return Response({"detail": "Un certificat a été délivré pour cette tentative : elle ne peut pas être réinitialisée."}, status=400)
    audit.log(request, "reset_attempt", attempt, old=services.attempt_summary(attempt))
    attempt.delete()
    return Response(status=204)


_reset_attempt.__name__ = "reset"
AttemptViewSet.reset = action(detail=True, methods=["post"])(_reset_attempt)
