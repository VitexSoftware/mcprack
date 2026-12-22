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
    ("devstral-small", 131072, (0.7708, 9.8497, 0.077), True, False),
    ("gemma-4-12b", 32768, (0.394, 6.3319, 0.0394), True, False),
    ("qwen3-14b", 32768, (0.394, 6.1136, 0.0394), True, False),
    ("qwen3-30b-a3b", 65536, (0.197, 1.9699, 0.0197), True, False),
    ("qwen3-vl-32b", 16384, (1.4775, 13.638, 0.1478), True, False),
    ("qwen3-vl-8b", 32768, (0.2728, 3.9399, 0.0273), True, False),
    ("qwen3.5-27b", 32768, (1.1403, 12.482, 0.114), True, True),
    ("qwen3.5-9b", 131072, (0.255, 5.4258, 0.0255), True, False),
    ("qwen3.8-27b", 131072, (1.1403, 12.482, 0.114), True, False),
]

# name, address ("" = LLM_UPSTREAM_*), calls at once, models it lists
LLM_BACKENDS = [
    ("local", "", 2, [m[0] for m in LLM_MODELS]),
    ("gpu2", "http://gpu2.example.test:8080/v1", 4, ["devstral-small", "qwen3.5-27b", "qwen3.8-27b"]),
]
