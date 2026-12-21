"""Landing page for the verified chart site. No patient data."""

from urllib.parse import urlencode

import frappe

from open_chart.staff_sso import adapter

no_cache = 1


def get_context(context):
    oidc, cfg = adapter()
    if frappe.session.user == "Guest" or frappe.flags.verified_clinician != frappe.session.user:
        raise frappe.PermissionError
    context.office = cfg["practice"].title()
    context.clinician = frappe.session.user
    context.back = oidc.APP + "/home?" + urlencode({"practice": cfg["practice"]})
