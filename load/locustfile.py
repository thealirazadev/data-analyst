"""Load test for a running data analyst API.

    uv run --with locust locust -f load/locustfile.py --host http://127.0.0.1:8000

Set ANALYST_API_TOKEN to the server's token. Every question costs model calls, so point
LLM_BASE_URL at a cheap model or a stub for capacity tests; with a real model this measures your
provider's latency as much as the service. Expect 503s once ANALYST_MAX_CONCURRENT is reached:
that is the server protecting itself, and the share of them is the number to watch.
"""

import os
import random

from locust import HttpUser, between, task

QUESTIONS = [
    "Which region brings in the most revenue?",
    "How did monthly order volume change this year?",
    "Do members spend more per order than guests?",
    "Which product category sells the most units?",
]


class Analyst(HttpUser):
    wait_time = between(1.0, 3.0)

    def on_start(self) -> None:
        self.client.headers["Authorization"] = f"Bearer {os.environ['ANALYST_API_TOKEN']}"

    @task(5)
    def ask(self) -> None:
        self.client.post("/ask", json={"question": random.choice(QUESTIONS)}, name="/ask")

    @task(1)
    def schema(self) -> None:
        self.client.get("/schema", name="/schema")
