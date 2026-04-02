import json
from fidic_agent.config import RUNTIME
from fidic_agent.agent import handle_message
from fidic_agent.data.contract import ContractSource
from fidic_agent.state import get_store
from fidic_agent.state.local_store import LocalStore
from fidic_agent.compliance import decorate_output, build_audit_record
from fidic_agent.prompts.system_prompt import load_local_context


def lambda_handler(event, context):
    """AWS Lambda entry point."""
    body = event.get("body", "{}")
    if isinstance(body, str):
        body = json.loads(body)

    session_id = body.get("session_id", "default")
    user_message = body.get("message", "")

    # ---- Store selection + tenant isolation ----
    # SECURITY INVARIANT: tenant_id NEVER comes from the request body.
    # Accepting tenant_id from the body would allow any authenticated user
    # to read/write another tenant's sessions and audit records — a
    # complete tenant isolation bypass.
    #
    # In lambda mode: tenant_id is extracted from the Lambda Authorizer.
    # The Authorizer decodes the Cognito JWT, extracts the tenant claim,
    # and places it in event.requestContext.authorizer.tenant_id.
    # TODO: Wire this when Lambda Authorizer is built (Phase 4).
    #
    # In local mode: single-tenant development, no tenant_id needed.
    # LocalStore doesn't take tenant_id — it uses flat JSON files.
    store = get_store()

    if RUNTIME == "lambda":
        tenant_id = event["requestContext"]["authorizer"]["tenant_id"]
        messages = store.load_session(tenant_id, session_id)
        # TODO: Load contract_context from DynamoDB tenant config
        # (PK=TENANT#{tenant_id}, SK=CONFIG#book_context)
        # For now, pass empty string — agent works from search results only.
        contract_context = ""
    else:
        messages = store.load_session(session_id)
        contract_context = load_local_context()

    data_source = ContractSource()
    response_text, messages = handle_message(
        user_message, messages, data_source, contract_context=contract_context
    )

    if RUNTIME == "lambda":
        store.save_session(tenant_id, session_id, messages)
        store.append_audit(tenant_id, session_id, build_audit_record(response_text))
    else:
        store.save_session(session_id, messages)
        store.append_audit(session_id, build_audit_record(response_text))

    decorated = decorate_output(response_text)

    return {
        "statusCode": 200,
        "body": json.dumps(decorated, ensure_ascii=False)
    }


def run_local():
    """Local terminal mode for development."""
    import sys
    import io
    sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8', errors='replace')
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

    print("\nFIDIC Contract Analyst — Lambda-Ready Architecture")
    print(f"Runtime: {RUNTIME}")

    data_source = ContractSource()
    store = LocalStore()
    session_id = "local_dev"
    messages = store.load_session(session_id)
    contract_context = load_local_context()

    print("Type 'quit' to exit, 'reset' to start new event.\n")

    while True:
        user_input = input("Engineer: ").strip()

        if user_input.lower() == 'quit':
            print("Session ended.")
            break

        if user_input.lower() == 'reset':
            messages = []
            store.save_session(session_id, messages)
            print("\n--- Conversation reset. ---\n")
            continue

        response_text, messages = handle_message(
            user_input, messages, data_source, contract_context=contract_context
        )

        store.append_audit(session_id, build_audit_record(response_text))

        print(f"\n{'='*60}")
        print(response_text)
        print(f"{'='*60}\n")

        store.save_session(session_id, messages)


if __name__ == "__main__":
    if RUNTIME == "lambda":
        print("Lambda mode — use lambda_handler()")
    else:
        run_local()
