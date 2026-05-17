# T142 Pass-2 T-Q-11 — semgrep fixture for rule 3:
# governium-dec022-direct-chroma-query
#
# Lines tagged with the rule annotation should fire; OK lines should not.
# Run via: semgrep --test --config=.github/semgrep-rules/governium.yaml \
#   .github/semgrep-rules/tests/governium-rule-3-chroma-query.py


# --- Should match rule 3 (direct chroma/collection query) ---


def search_violation_1(chroma):
    # ruleid: governium-dec022-direct-chroma-query
    return chroma.query(query_texts=["test"])


def search_violation_2(collection):
    # ruleid: governium-dec022-direct-chroma-query
    return collection.query(n_results=5)


class MyWrapper:
    def __init__(self):
        self.collection = None

    def search(self):
        # ruleid: governium-dec022-direct-chroma-query
        return self.collection.query(query_texts=["x"])


# --- Should NOT match rule 3 (allowed call shapes) ---


def search_ok_1(source):
    # ok: governium-dec022-direct-chroma-query
    return source.search(query="test")


def search_ok_2(collection):
    # ok: governium-dec022-direct-chroma-query
    return collection.get(ids=["foo"])


def search_ok_3(collection):
    # ok: governium-dec022-direct-chroma-query
    return collection.count()
