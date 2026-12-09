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
