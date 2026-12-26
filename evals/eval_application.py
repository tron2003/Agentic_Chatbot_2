"""
Is the answer itself good? Correctness, completeness and style, judged with DeepEval's G-Eval.

    python evals/run_eval.py --no-judge   # 1. answers to the golden set (server running)
    python evals/eval_application.py      # 2. scores the newest report (no server needed)

Correctness and completeness compare the answer with the case's reference answer; style looks at the answer alone.
The grading steps and score levels are in src/agentic_chatbot/evals/deepeval_adapter.py. One judge call per score.
"""

from __future__ import annotations

from deepeval_eval import main

if __name__ == "__main__":
    raise SystemExit(main("APPLICATION_METRICS", __doc__))
