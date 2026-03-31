import json
from fidic_agent.config import RUNTIME
from fidic_agent.agent import handle_message
from fidic_agent.data.contract import ContractSource
from fidic_agent.state.local_store import LocalStore
from fidic_agent.compliance import decorate_output, build_audit_record

def lambda_handler(event, context):
    """AWS Lambda entry point."""
    body = event.get("body", "{}")
    if isinstance(body, str):
        body = json.loads(body)

    session_id = body.get("session_id", "default")
    user_message = body.get("message", "")

    # TODO Day 15: Replace with DynamoStore
    store = LocalStore()
    data_source = ContractSource()

    messages = store.load_session(session_id)
    response_text, messages = handle_message(user_message, messages, data_source)
    store.save_session(session_id, messages)

    decorated = decorate_output(response_text)
    store.append_audit(session_id, build_audit_record(response_text))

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

        response_text, messages = handle_message(user_input, messages, data_source)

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
