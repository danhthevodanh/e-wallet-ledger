.PHONY: install db test demo run clean

install:
	pip install -r requirements.txt

db:            ## start Postgres in Docker (wallet + wallet_test databases)
	docker compose up -d --wait

test:          ## the whole suite: rules, flows, reconciliation, concurrency, properties, API
	python -m pytest -q

demo:          ## the whiteboard scenario, printed step by step
	PYTHONPATH=. python scripts/demo.py

run:           ## the API at http://localhost:8000/docs
	uvicorn wallet.api:app --reload

clean:
	docker compose down -v
