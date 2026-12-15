from open_chart.clinician_sso import current_office
import frappe

no_cache = 1


def get_context(context):
    if not frappe.conf.get("openchart_oidc"):
        raise frappe.DoesNotExistError
    binding = None if frappe.form_dict.get("unavailable") else current_office()
    context.office, context.practice_id = binding or (None, None)
