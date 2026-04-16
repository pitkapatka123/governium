"""
State store package — provides session and audit persistence.

get_store() returns the correct store implementation based on RUNTIME:
  - "local":  LocalStore (JSON files in local_data/)
  - "lambda": DynamoStore (DynamoDB single-table design)

WHY both stores coexist: LocalStore lets developers run the agent locally
without AWS credentials or a DynamoDB table. DynamoStore is production-only.
Future Lambdas (Ingestion, Erasure) should use get_store() to get the
right store without duplicating the if/else.
"""


def get_store():
    """
    Factory function: returns the appropriate store for the current runtime.

    Local mode:  LocalStore — JSON file-based, zero AWS dependencies.
    Lambda mode: DynamoStore — DynamoDB-backed, tenant-isolated, TTL-managed.
    """
    # Lazy imports inside the function to:
    # 1. Avoid importing boto3 in local mode (not needed)
    # 2. Read RUNTIME/DYNAMODB_TABLE at call time, not import time
    #    (important for tests that patch config values)
    from ..config import RUNTIME, DYNAMODB_TABLE

    if RUNTIME == "lambda":
        from .dynamo_store import get_dynamo_store
        return get_dynamo_store(DYNAMODB_TABLE)
    else:
        from .local_store import LocalStore
        return LocalStore()
