"""Build data/saas_demo.sqlite. See agent/demo_db.py for what is in it."""
from agent.demo_db import build

if __name__ == "__main__":
    print(f"ok: {build()}")
