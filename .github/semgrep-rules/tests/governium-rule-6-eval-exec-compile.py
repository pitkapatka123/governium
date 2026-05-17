# T142 Pass-2 T-Q-11 — semgrep fixture for rule 6:
# governium-eval-exec-compile-ban
#
# Run via: semgrep --test --config=.github/semgrep-rules/governium.yaml \
#   .github/semgrep-rules/tests/governium-rule-6-eval-exec-compile.py


# Should match rule 6.


def eval_violation():
    # ruleid: governium-eval-exec-compile-ban
    return eval("1+1")


def exec_violation():
    # ruleid: governium-eval-exec-compile-ban
    exec("x = 1")


def compile_violation():
    # ruleid: governium-eval-exec-compile-ban
    return compile("a", "<str>", "eval")


# Should NOT match (different names with `eval`-substring).


def my_eval_helper(x):
    # ok: governium-eval-exec-compile-ban
    return x * 2


def calls_evaluator(evaluator):
    # ok: governium-eval-exec-compile-ban
    return evaluator(42)
