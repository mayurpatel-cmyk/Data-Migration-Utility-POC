from functools import lru_cache

from app.services.validators.validator_factory import ValidatorFactory


@lru_cache(maxsize=16)
def _validator_for(target_crm: str):
    """
    One validator instance per CRM for the lifetime of the process. SalesforceValidator.__init__ builds the ISO
    country / subdivision lookup tables from pycountry (thousands of entries); doing that once per chunk was pure
    overhead. Validators hold only read-only lookup tables, so sharing the instance is safe.
    """
    return ValidatorFactory.get_validator(target_crm)


def process_validation_batch(records: list, mappings: list, dedupe_key: str, target_rules: dict, date_format: str = "", target_crm: str = "salesforce") -> dict:
    """
    Acts as a gateway. Dynamically loads the specific Validation Strategy
    for the requested Target CRM and executes the data check.
    """
    validator_engine = _validator_for((target_crm or "salesforce").lower())

    return validator_engine.validate(
        records=records,
        mappings=mappings,
        dedupe_key=dedupe_key,
        target_rules=target_rules,
        date_format=date_format
    )
