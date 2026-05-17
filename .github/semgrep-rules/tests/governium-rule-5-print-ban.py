# T142 Pass-2 T-Q-11 — semgrep fixture for rule 5:
# governium-print-ban
#
# Run via: semgrep --test --config=.github/semgrep-rules/governium.yaml \
#   .github/semgrep-rules/tests/governium-rule-5-print-ban.py


# Should match rule 5 (print in lambda runtime path).


def lambda_handler(event, context):
    # ruleid: governium-print-ban
    print("hello from lambda")


def another_function():
    # ruleid: governium-print-ban
    print(f"value is {1}")


def f_string_print():
    x = 42
    # ruleid: governium-print-ban
    print(f"x={x}")


# Should NOT match (already-permitted call sites use logging).


def emits_via_logger(log):
    # ok: governium-print-ban
    log.info("structured emission")


def emits_via_logging_utils():
    from contract_agent import logging_utils

    # ok: governium-print-ban
    logging_utils.log_event("event_name", {"k": "v"})
