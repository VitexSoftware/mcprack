"""Fictitious accounts and servers seeded into the e2e database."""

ADMIN = ("jana.admin", "Correct-Horse-Battery-9")
USER = ("petr.uzivatel", "Another-Strong-Passw0rd")

SERVERS = [
    # name, label, category, description
    ("zabbix", "Zabbix", "Monitoring", "Access to the Zabbix API: hosts, problems, triggers."),
    ("netbox", "NetBox", "Monitoring", "Read-only access to the NetBox inventory."),
    ("redmine", "Redmine", "Collaboration", "Issues, projects and time entries in Redmine."),
    ("abraflexi", "AbraFlexi", "Business", "Invoices and contacts in the AbraFlexi ERP."),
    ("filesystem", "Filesystem", "Local tools", "File operations on the local Linux file system."),
]

# fixed, so that a screenshot can address the page of the first server
FIRST_SERVER_UUID = "00000000-0000-4000-8000-000000000001"

LLM_UPSTREAM_BASE_URL = "http://llm.example.test:8080/v1"

LLM_MODELS = [
    # alias, context, price in/out/cache per 1M, enabled, default
    ("qwen3.5-27b", 32768, (0.6, 11.0, 0.06), True, True),
    ("qwen3.5-9b", 131072, (0.18, 3.9, 0.018), True, False),
    ("qwen3-14b", None, (0.0, 0.0, 0.0), False, False),
    ("gemma-4-12b", None, (0.0, 0.0, 0.0), False, False),
]
