"""Presentation helpers for Printy Backend Admin.

These tags only shape the admin chrome (icons, human descriptions and
dashboard grouping). They never change querysets, permissions or model data.
"""
from __future__ import annotations

from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

register = template.Library()


# 24x24 stroke icon paths. Kept inline so the admin works offline and without
# loading a third-party icon font.
ICON_PATHS = {
    "dashboard": '<path d="M3 3h7v9H3zM14 3h7v5h-7zM14 12h7v9h-7zM3 16h7v5H3z"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
    "shop": '<path d="M3 9l1.5-5h15L21 9"/><path d="M4 9v11h16V9"/><path d="M3 9a3 3 0 0 0 6 0 3 3 0 0 0 6 0 3 3 0 0 0 6 0"/><path d="M9 20v-6h6v6"/>',
    "quote": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 13h8M8 17h5"/>',
    "job": '<rect x="3" y="7" width="18" height="13" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M3 12h18"/>',
    "payment": '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M2 10h20"/><path d="M6 15h4"/>',
    "pricing": '<path d="M20.59 13.41 13.42 20.6a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.5"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1.08-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1.08 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    "workflow": '<circle cx="6" cy="6" r="3"/><circle cx="18" cy="18" r="3"/><path d="M8.5 8.5l7 7"/><path d="M18 6v6h-6"/>',
    "bell": '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>',
    "box": '<path d="M21 8l-9-5-9 5 9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/><path d="M12 13v8"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/>',
    "tag": '<path d="M20.59 13.41 13.42 20.6a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.5"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="M2 7l10 6 10-6"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    "truck": '<path d="M1 3h15v13H1z"/><path d="M16 8h4l3 3v5h-7V8z"/><circle cx="5.5" cy="18.5" r="2.5"/><circle cx="18.5" cy="18.5" r="2.5"/>',
    "key": '<circle cx="7.5" cy="15.5" r="5.5"/><path d="M11.5 11.5 21 2"/><path d="M17 6l3 3"/><path d="M15 8l2 2"/>',
    "chart": '<path d="M3 3v18h18"/><path d="M7 16v-5M12 16V8M17 16v-8"/>',
}


MODEL_ICONS = {
    "accounts.user": "users",
    "accounts.userprofile": "users",
    "accounts.managerlock": "shield",
    "account.emailaddress": "mail",
    "account.emailconfirmation": "mail",
    "shops.shop": "shop",
    "inventory.machine": "box",
    "inventory.paper": "file",
    "catalog.product": "box",
    "catalog.productcategory": "tag",
    "catalog.productfinishingoption": "tag",
    "catalog.productimage": "file",
    "quotes.quoterequest": "quote",
    "quotes.quote": "quote",
    "quotes.quoteitem": "quote",
    "quotes.quoteversion": "clock",
    "quotes.quotefinancialsplit": "chart",
    "quotes.productionoption": "settings",
    "quotes.calculatordraft": "file",
    "quotes.quotesharelink": "link",
    "quotes.managerassignmentdelivery": "mail",
    "quotes.pricetransaction": "payment",
    "jobs.managedjob": "job",
    "jobs.jobassignment": "users",
    "jobs.jobfile": "file",
    "jobs.jobstatusevent": "clock",
    "jobs.managedjobpayout": "payment",
    "production.productionorder": "job",
    "payments.payment": "payment",
    "payments.mpesastkrequest": "payment",
    "payments.paymentphoneconsent": "shield",
    "mpesa_payments.mpesapayment": "payment",
    "mpesa_payments.mpesacallbacklog": "clock",
    "mpesa_payments.mpesaaccesstoken": "key",
    "pricing.platformfeepolicy": "settings",
    "pricing.printingrate": "pricing",
    "pricing.finishingrate": "pricing",
    "pricing.speedtier": "clock",
    "pricing.timewindowrule": "clock",
    "pricing.publicholiday": "clock",
    "pricing.wastepolicy": "settings",
    "pricing.setupcostpolicy": "settings",
    "pricing.quantitypricingtier": "chart",
    "pricing.estimatepolicy": "settings",
    "pricing.volumediscount": "tag",
    "pricing.shoppricingsettings": "shop",
    "pricing.shopratecardsetup": "shop",
    "pricing.shopspeedtieroptin": "clock",
    "pricing.shoptimewindowoptin": "clock",
    "workflow.workflowjob": "workflow",
    "workflow.workflowmanager": "users",
    "workflow.workflowprinter": "shop",
    "notifications.notification": "bell",
    "contact.contactmessage": "mail",
}


MODEL_DESCRIPTIONS = {
    "accounts.user": "Administrators, managers, partners and client accounts.",
    "accounts.userprofile": "Public profile, manager verification and capacity settings.",
    "accounts.managerlock": "Client-to-manager lock relationships.",
    "account.emailaddress": "Verified and primary email addresses for accounts.",
    "shops.shop": "Printing partner shops, contacts, hours and readiness.",
    "inventory.machine": "Shop machines and their printing rates.",
    "inventory.paper": "Paper stock, sheet sizes, GSM and pricing.",
    "catalog.product": "Products, pricing modes, dimensions and finishing options.",
    "catalog.productcategory": "Product categories grouped by shop.",
    "catalog.productfinishingoption": "Default finishing options linked to products.",
    "catalog.productimage": "Gallery images for products.",
    "quotes.quoterequest": "Incoming buyer quote requests and their items.",
    "quotes.quote": "Issued quotes, totals, turnaround and client status.",
    "quotes.quoteitem": "Line items with sheet, booklet and finishing pricing.",
    "quotes.quoteversion": "Read-only history of quote revisions and outcomes.",
    "quotes.quotefinancialsplit": "Read-only fee, payout and margin breakdown per quote.",
    "quotes.productionoption": "Production routing options attached to requests.",
    "quotes.calculatordraft": "Saved public calculator sessions.",
    "quotes.quotesharelink": "Share links generated for quotes.",
    "quotes.managerassignmentdelivery": "Read-only log of manager assignment alerts.",
    "quotes.pricetransaction": "Append-only verified price transactions.",
    "jobs.managedjob": "End-to-end managed print jobs, workflow and fulfilment.",
    "jobs.jobassignment": "Shop assignments and reassignment trail for a job.",
    "jobs.jobfile": "Artwork, proof and customer files attached to jobs.",
    "jobs.jobstatusevent": "Audit trail of job status events.",
    "jobs.managedjobpayout": "Manager and printer payouts with release references.",
    "production.productionorder": "Legacy production order anchor linked to jobs.",
    "payments.payment": "Client payments, provider references and confirmation state.",
    "payments.mpesastkrequest": "M-Pesa STK push attempts for a payment.",
    "payments.paymentphoneconsent": "Recorded phone payment consents.",
    "mpesa_payments.mpesapayment": "M-Pesa payments and reconciliation state.",
    "mpesa_payments.mpesacallbacklog": "Raw Daraja callback log for reconciliation.",
    "mpesa_payments.mpesaaccesstoken": "Cached Daraja access tokens.",
    "pricing.platformfeepolicy": "Platform fee split policy and thresholds.",
    "pricing.printingrate": "Per-machine printing prices by sheet size and colour.",
    "pricing.finishingrate": "Finishing service rates and billing rules.",
    "pricing.speedtier": "Turnaround speed multipliers.",
    "pricing.timewindowrule": "Time-window pricing rules and holiday handling.",
    "pricing.publicholiday": "Public holiday calendar used by pricing.",
    "pricing.wastepolicy": "Waste and spoilage allowances.",
    "pricing.setupcostpolicy": "Setup time, labour and handling fees.",
    "pricing.quantitypricingtier": "Quantity-based price multipliers and floors.",
    "pricing.estimatepolicy": "Policy thresholds for public price estimates.",
    "pricing.volumediscount": "Shop-scoped volume discounts.",
    "pricing.shoppricingsettings": "Per-shop pricing activation.",
    "pricing.shopratecardsetup": "Rate card completion state per shop.",
    "pricing.shopspeedtieroptin": "Shop opt-in to speed tiers.",
    "pricing.shoptimewindowoptin": "Shop opt-in to time-window rules.",
    "workflow.workflowjob": "Workflow demo job records.",
    "workflow.workflowmanager": "Workflow demo manager records.",
    "workflow.workflowprinter": "Workflow demo printer records.",
    "notifications.notification": "In-app notifications delivered to users.",
    "contact.contactmessage": "Messages submitted through the contact form.",
}


APP_ICONS = {
    "accounts": "users",
    "account": "mail",
    "auth": "shield",
    "shops": "shop",
    "inventory": "box",
    "catalog": "box",
    "quotes": "quote",
    "jobs": "job",
    "production": "job",
    "payments": "payment",
    "mpesa_payments": "payment",
    "pricing": "pricing",
    "workflow": "workflow",
    "notifications": "bell",
    "contact": "mail",
}

APP_DISPLAY_NAMES = {
    "accounts": "Accounts & Users",
    "account": "Email Addresses",
    "auth": "Auth & Groups",
    "shops": "Shops",
    "inventory": "Inventory",
    "catalog": "Catalog",
    "quotes": "Quotes",
    "jobs": "Managed Jobs",
    "production": "Production",
    "payments": "Payments",
    "mpesa_payments": "M-Pesa Payments",
    "pricing": "Pricing & Policies",
    "workflow": "Workflow",
    "notifications": "Notifications",
    "contact": "Contact",
}


# Dashboard sections. Ordered; apps not listed here fall into "Other".
DASHBOARD_SECTIONS = (
    {
        "key": "accounts",
        "title": "Accounts and Users",
        "description": "Administrators, user profiles, roles and verified email addresses.",
        "icon": "users",
        "apps": ("accounts", "account", "auth"),
    },
    {
        "key": "shops",
        "title": "Shops and Printing Partners",
        "description": "Printing partners, machines, paper stock and the product catalog.",
        "icon": "shop",
        "apps": ("shops", "inventory", "catalog"),
    },
    {
        "key": "quotes",
        "title": "Quote Requests and Quotes",
        "description": "Buyer requests, line items, revisions, pricing splits and share links.",
        "icon": "quote",
        "apps": ("quotes",),
    },
    {
        "key": "jobs",
        "title": "Managed Jobs and Production",
        "description": "Job lifecycle, shop assignments, artwork files, events and payouts.",
        "icon": "job",
        "apps": ("jobs", "production"),
    },
    {
        "key": "payments",
        "title": "Payments and Financial Records",
        "description": "Client payments, STK requests, M-Pesa reconciliation and consent records.",
        "icon": "payment",
        "apps": ("payments", "mpesa_payments"),
    },
    {
        "key": "pricing",
        "title": "Pricing and Platform Configuration",
        "description": "Fee policies, printing and finishing rates, speed tiers and discounts.",
        "icon": "settings",
        "apps": ("pricing",),
    },
    {
        "key": "operations",
        "title": "Workflow and Operations",
        "description": "Workflow records, notifications and contact messages.",
        "icon": "workflow",
        "apps": ("workflow", "notifications", "contact"),
    },
)


def _svg(path, css_class="pi-icon"):
    return mark_safe(
        f'<svg class="{css_class}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" '
        f'aria-hidden="true" focusable="false">{ICON_PATHS.get(path, ICON_PATHS["file"])}</svg>'
    )


@register.simple_tag
def icon(name, css_class="pi-icon"):
    return _svg(name, css_class)


@register.simple_tag
def model_icon(app_label, model_name, css_class="pi-icon"):
    key = f"{app_label}.{model_name}".lower()
    return _svg(MODEL_ICONS.get(key, "file"), css_class)


@register.filter
def model_description(app_label, model_name):
    return MODEL_DESCRIPTIONS.get(f"{app_label}.{model_name}".lower(), "")


@register.filter
def app_display_name(app_label):
    return APP_DISPLAY_NAMES.get(str(app_label).lower(), "")


@register.simple_tag
def app_icon(app_label, css_class="pi-icon"):
    return _svg(APP_ICONS.get(str(app_label).lower(), "box"), css_class)


@register.simple_tag
def dashboard_sections(app_list):
    """Group Django's permission-filtered app_list into Printy sections.

    Preserves every app/model Django returned, including their permission-aware
    admin/add URLs; unknown apps are collected in a final "Other" section.
    """
    apps_by_label = {}
    for app in app_list or []:
        if not app.get("models"):
            continue
        apps_by_label[app["app_label"]] = app

    used = set()
    sections = []
    for spec in DASHBOARD_SECTIONS:
        apps = []
        for label in spec["apps"]:
            app = apps_by_label.get(label)
            if app is not None and label not in used:
                apps.append(app)
                used.add(label)
        if apps:
            sections.append({**spec, "apps": apps})

    other_apps = [
        app for label, app in apps_by_label.items() if label not in used and app.get("models")
    ]
    if other_apps:
        sections.append(
            {
                "key": "other",
                "title": "Other Administration",
                "description": "Additional registered administration models.",
                "icon": "box",
                "apps": other_apps,
            }
        )
    return sections


@register.filter
def nested_at(items, index):
    try:
        return items[int(index)]
    except (TypeError, ValueError, IndexError):
        return None


@register.filter
def initials(value):
    text = str(value or "").strip()
    if not text:
        return "?"
    parts = [part for part in text.replace(".", " ").replace("_", " ").split() if part]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return text[:2].upper()


@register.filter
def badge_tone(value):
    """Map common admin status values onto restrained badge tones."""
    raw = str(value or "").strip().lower().replace(" ", "_")
    success = {
        "paid", "confirmed", "accepted", "released", "completed", "complete",
        "active", "verified", "success", "sent", "ready", "delivered", "in_production",
        "payment_confirmed", "assigned", "release_ready", "live", "enabled", "ok", "true",
    }
    warning = {
        "pending", "processing", "awaiting_payment", "assignment_pending", "submitted",
        "quoted", "modified", "draft", "in_progress", "viewed", "sent", "confirmation_pending",
        "awaiting_shop_action", "awaiting_client_reply", "needs_review", "initiated", "quoted",
    }
    danger = {
        "failed", "rejected", "declined", "expired", "cancelled", "refunded", "dispute_open",
        "payout_on_hold", "amount_mismatch", "duplicate", "false", "inactive", "error",
    }
    if raw in success:
        return "success"
    if raw in warning:
        return "warning"
    if raw in danger:
        return "danger"
    return "neutral"
