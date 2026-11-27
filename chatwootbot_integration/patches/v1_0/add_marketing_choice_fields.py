from chatwootbot_integration.setup import create_app_custom_fields


def execute():
	"""Marketing choice fields on CRM Lead and Contact (idempotent; a fresh install gets them from
	after_install). Trial Order gets its field from its own JSON."""
	create_app_custom_fields()
