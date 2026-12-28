"""RBAC : matrice rôle -> ressource -> verbes."""
from rest_framework.permissions import BasePermission

# Rôles
AKWABA_ADMIN = "akwaba_admin"
DIRECTOR = "director"
SECRETARY = "secretary"
ACCOUNTANT = "accountant"
ORG_ADMIN = "org_admin"
HR = "hr"
TRAINING_MANAGER = "training_manager"
ORG_ACCOUNTANT = "org_accountant"
ORG_DIRECTION = "org_direction"
CASHIER = "cashier"
FINANCE_MANAGER = "finance_manager"
AUDITOR = "auditor"
INSTRUCTOR = "instructor"
LEARNER = "learner"

ROLE_CHOICES = [
    (AKWABA_ADMIN, "Administrateur Akwaba"),
    (DIRECTOR, "Directeur d'auto-école"),
    (SECRETARY, "Secrétaire"),
    (ACCOUNTANT, "Comptable"),
    (CASHIER, "Caissier"),
    (FINANCE_MANAGER, "Responsable financier"),
    (AUDITOR, "Auditeur"),
    (ORG_ADMIN, "Administrateur d'entreprise"),
    (HR, "RH"),
    (TRAINING_MANAGER, "Responsable formation"),
    (ORG_ACCOUNTANT, "Comptable entreprise"),
    (ORG_DIRECTION, "Direction"),
    (INSTRUCTOR, "Moniteur"),
    (LEARNER, "Apprenant"),
]

SCHOOL_ROLES = {DIRECTOR, SECRETARY, ACCOUNTANT, CASHIER, FINANCE_MANAGER, AUDITOR}
ORG_ROLES = {ORG_ADMIN, HR, TRAINING_MANAGER, ORG_ACCOUNTANT, ORG_DIRECTION}

VERBS = ("view", "create", "change", "delete", "validate", "export", "print", "administer")
ALL = set(VERBS)
RO = {"view"}
RW = {"view", "create", "change"}
RWD = {"view", "create", "change", "delete"}
VE = {"view", "export", "print"}

RESOURCES = [
    "users", "schools", "agencies", "trainings", "learners", "documents", "courses", "questions",
    "quizzes", "attempts", "instructors", "vehicles", "maintenance", "fuel", "rooms", "lessons",
    "evaluations", "organizations", "contracts", "cohorts", "groups", "invoices", "payments",
    "installments", "expenses", "exams", "certificates", "reports", "plans", "subscriptions",
    "audit", "notifications", "imports", "quotes", "subscription_orders", "member_subscriptions",
    "individual_quotes", "recycling_items", "recycling_reminder_settings", "alert_settings", "virtual_classes",
    "permit_candidates", "permit_bundles", "offer_category_prices", "offer_type_configs", "message_templates", "quote_reject_reasons",
    # module de caisse
    "cash_registers", "cash_sessions", "cash_movements", "financial_accounts", "transfers", "refunds",
    "revenue_categories", "expense_categories", "fee_rules", "cash_permissions", "payment_reminders", "receipts",
    "finance_settings", "cash_reports", "contact_messages",
    "promo_codes",   # codes promotionnels sur les offres : directeur et administrateur Akwaba (via « * »)
]
CASH_RESOURCES = ["cash_registers", "cash_sessions", "cash_movements", "financial_accounts", "transfers", "refunds",
                  "revenue_categories", "expense_categories", "fee_rules", "cash_permissions", "payment_reminders", "receipts",
                  "finance_settings", "cash_reports"]

MATRIX = {
    AKWABA_ADMIN: {"*": ALL},
    DIRECTOR: {
        "*": ALL,
        "plans": ALL, "subscriptions": RO, "schools": {"view", "change"}, "quotes": set(),
    },
    SECRETARY: {
        "learners": RWD | {"validate"}, "documents": RWD, "lessons": RWD, "cohorts": RWD, "groups": RWD,
        "organizations": RW, "contracts": RO, "invoices": RW | {"print"}, "payments": RW | {"print"},
        "installments": RW, "agencies": RO, "trainings": RO, "courses": RW, "questions": RO,
        "quizzes": RO, "instructors": RO, "vehicles": RO, "rooms": RO, "exams": RW, "certificates": RO | {"print"},
        "attempts": RO, "evaluations": RO, "schools": RO, "reports": RO, "users": RO, "notifications": RO,
        "plans": RO, "subscription_orders": {"view", "create"}, "member_subscriptions": RO,
        "individual_quotes": RWD | {"validate", "print"}, "recycling_items": RO, "offer_type_configs": RO,
        "recycling_reminder_settings": RO, "virtual_classes": RWD, "permit_candidates": RWD, "permit_bundles": RO, "offer_category_prices": RO,
        # §produit — messages candidat (e-mail/WhatsApp) et motifs de refus liés aux devis : la secrétaire
        # traite les devis au quotidien (individual_quotes ci-dessus en RWD) et doit pouvoir créer/modifier
        # ces deux ressources depuis l'admin, pas seulement les consulter (contrairement à offer_type_configs/
        # recycling_items, dont elle ne fait QUE consulter le paramétrage défini par la direction).
        "message_templates": RWD, "quote_reject_reasons": RWD, "contact_messages": RWD,
    },
    ACCOUNTANT: {
        "invoices": ALL, "payments": ALL, "installments": ALL, "expenses": ALL, "reports": ALL,
        "learners": RO, "organizations": RO, "contracts": RO, "cohorts": RO, "agencies": RO,
        "trainings": RO, "vehicles": RO, "instructors": RO, "maintenance": RO, "fuel": RO,
        "schools": RO, "notifications": RO, "plans": RO, "subscription_orders": RO, "member_subscriptions": {"view", "administer"},
    },
    ORG_ADMIN: {
        "learners": RW | {"export"}, "cohorts": RO, "groups": RO, "contracts": RO, "invoices": VE,
        "payments": VE, "installments": RO, "reports": VE, "certificates": VE, "attempts": RO, "exams": RO,
        "organizations": RO, "trainings": RO, "lessons": RO, "notifications": RO, "users": RW, "evaluations": RO,
        "imports": {"create", "view"}, "plans": RO, "subscription_orders": {"view", "create"},
        "member_subscriptions": {"view", "change"},
    },
    HR: {
        "learners": RW | {"export"}, "cohorts": RO, "groups": RO, "contracts": RO, "reports": VE,
        "certificates": VE, "attempts": RO, "exams": RO, "organizations": RO, "trainings": RO, "lessons": RO,
        "notifications": RO, "evaluations": RO, "imports": {"create", "view"}, "plans": RO,
        "member_subscriptions": RO,
    },
    TRAINING_MANAGER: {
        "learners": RO | {"export"}, "cohorts": RO, "groups": RO, "contracts": RO, "reports": VE,
        "certificates": VE, "attempts": RO, "exams": RO, "organizations": RO, "trainings": RO,
        "lessons": RO, "evaluations": RW, "notifications": RO, "plans": RO, "member_subscriptions": RO,
    },
    ORG_ACCOUNTANT: {
        "invoices": VE, "payments": VE, "installments": RO, "contracts": RO, "reports": VE,
        "organizations": RO, "cohorts": RO, "learners": RO, "notifications": RO, "plans": RO,
        "subscription_orders": RO, "member_subscriptions": RO,
    },
    ORG_DIRECTION: {
        "learners": VE, "cohorts": RO, "groups": RO, "contracts": RO, "invoices": VE, "payments": VE,
        "installments": RO, "reports": VE, "certificates": VE, "attempts": RO, "exams": RO,
        "organizations": RO, "trainings": RO, "notifications": RO, "plans": RO, "member_subscriptions": RO,
    },
    INSTRUCTOR: {
        "learners": RO, "lessons": {"view", "change", "create"}, "evaluations": RW, "vehicles": RO,
        "instructors": RO, "cohorts": RO, "groups": RO, "trainings": RO, "attempts": RO, "courses": RO,
        "notifications": RO, "rooms": RO, "virtual_classes": RW,
    },
    LEARNER: {
        "learners": RO, "documents": RO, "courses": RO, "quizzes": RO, "attempts": {"view", "create", "change"},
        "exams": RO, "certificates": RO | {"print"}, "invoices": RO | {"print"}, "payments": {"view", "create", "print"},
        "installments": RO, "lessons": RO, "evaluations": RO, "trainings": RO, "notifications": RO,
        "instructors": RO, "cohorts": RO, "schools": RO, "agencies": RO, "plans": RO, "receipts": RO | {"print"},
        "subscription_orders": {"view", "create"}, "member_subscriptions": RO, "virtual_classes": RO,
    },
}


_FINANCE_FULL = {r: ALL for r in CASH_RESOURCES}
_FINANCE_FULL.update({"invoices": ALL, "payments": ALL, "installments": ALL, "expenses": ALL, "reports": ALL,
                      "learners": RO, "organizations": RO, "contracts": RO, "cohorts": RO, "agencies": RO,
                      "trainings": RO, "schools": RO, "notifications": RO, "audit": RO, "users": RO})
_AUDITOR = {r: VE for r in CASH_RESOURCES}
_AUDITOR.update({"invoices": VE, "payments": VE, "installments": RO, "expenses": VE, "reports": VE, "learners": RO,
                 "organizations": RO, "contracts": RO, "cohorts": RO, "agencies": RO, "trainings": RO, "schools": RO,
                 "notifications": RO, "audit": RO})
_CASHIER = {
    "learners": RO, "invoices": RO | {"print"}, "payments": RW | {"print"}, "installments": RO, "expenses": RW,
    "trainings": RO, "agencies": RO, "schools": RO, "notifications": RO, "cohorts": RO,
    "cash_registers": RO, "cash_sessions": RW, "cash_movements": RO, "financial_accounts": RO,
    "revenue_categories": RO, "expense_categories": RO, "receipts": RO | {"print"}, "refunds": RW,
    "transfers": RW, "payment_reminders": RO,
}
MATRIX[FINANCE_MANAGER] = _FINANCE_FULL
MATRIX[AUDITOR] = _AUDITOR
MATRIX[CASHIER] = _CASHIER
# Comptable : consultation, rapprochements, exports (+ droits historiques sur factures/paiements/dépenses)
MATRIX[ACCOUNTANT].update({r: VE for r in CASH_RESOURCES})
MATRIX[ACCOUNTANT].update({"refunds": RW | {"export", "print"}, "transfers": RW | {"export", "print"}, "audit": RO})
# Secrétaire : encaisse et ouvre/clôture sa caisse, consulte catégories et reçus
MATRIX[SECRETARY].update({"cash_registers": RO, "cash_sessions": RW, "cash_movements": RO, "revenue_categories": RO,
                          "expense_categories": RO, "receipts": RO | {"print"}, "financial_accounts": RO, "refunds": RW,
                          "payment_reminders": RW})
MATRIX[DIRECTOR].update({r: ALL for r in CASH_RESOURCES})


# --- Droits fins du module de caisse (autorisables / interdisibles individuellement par l'administrateur)
CASH_PERMS = [
    ("create_payment", "Créer un encaissement"),
    ("change_payment", "Modifier une opération non validée"),
    ("cancel_payment", "Annuler un encaissement"),
    ("refund", "Demander un remboursement"),
    ("validate_refund", "Valider un remboursement"),
    ("validate_expense", "Valider une dépense"),
    ("apply_discount", "Accorder une remise sur facture"),
    ("open_register", "Ouvrir une caisse"),
    ("close_register", "Clôturer une caisse"),
    ("validate_ops", "Valider clôtures, transferts et paiements Mobile Money externes"),
    ("view_reports", "Consulter les rapports financiers"),
    ("export", "Exporter les données financières"),
    ("view_others", "Consulter les caisses des autres utilisateurs"),
]
_ALL_CASH = {k for k, _ in CASH_PERMS}
CASH_PERM_DEFAULTS = {
    AKWABA_ADMIN: _ALL_CASH, DIRECTOR: _ALL_CASH, FINANCE_MANAGER: _ALL_CASH,
    CASHIER: {"create_payment", "open_register", "close_register"},
    SECRETARY: {"create_payment", "open_register", "close_register"},
    ACCOUNTANT: {"view_reports", "export", "view_others"},
    AUDITOR: {"view_reports", "export", "view_others"},
}


def cash_can(user, key):
    """Droit fin de caisse : surcharge individuelle (CashPermission) sinon valeur par défaut du rôle."""
    if not user or not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    if user.role == AKWABA_ADMIN:
        return True
    override = getattr(user, "cash_permission", None)
    if override is not None:
        val = (override.overrides or {}).get(key)
        if val is not None:
            return bool(val)
    return key in CASH_PERM_DEFAULTS.get(user.role, set())


def allowed(user, resource, verb):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    perms = MATRIX.get(user.role, {})
    if user.role in (AKWABA_ADMIN,):
        return True
    grant = perms.get(resource)
    if grant is None:
        grant = perms.get("*", set())
    return verb in grant


def permissions_for(user):
    return {r: sorted(v for v in VERBS if allowed(user, r, v)) for r in RESOURCES}


def cash_perms_for(user):
    return {k: cash_can(user, k) for k, _ in CASH_PERMS}


ACTION_VERBS = {
    "list": "view", "retrieve": "view", "create": "create", "update": "change",
    "partial_update": "change", "destroy": "delete",
}


class RBACPermission(BasePermission):
    """Utilise `view.resource` et, pour les actions custom, `view.action_verbs`."""

    def has_permission(self, request, view):
        resource = getattr(view, "resource", None)
        if not resource:
            return bool(request.user and request.user.is_authenticated)
        action = getattr(view, "action", None)
        custom = getattr(view, "action_verbs", {}) or {}
        if action in custom:
            verb = custom[action]
        elif action in ACTION_VERBS:
            verb = ACTION_VERBS[action]
        else:
            verb = "view" if request.method in ("GET", "HEAD", "OPTIONS") else "change"
        return allowed(request.user, resource, verb)
