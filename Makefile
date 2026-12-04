.PHONY: install run test benchmark verify clean docker-build docker-run

PYTHON ?= python3
DB ?= artifacts/portfolio.db

install:
	$(PYTHON) -m pip install -r requirements.lock
	$(PYTHON) -m pip install --no-deps -e .

run:
	@mkdir -p artifacts
	@rm -f $(DB) $(DB)-wal $(DB)-shm
	PYTHONPATH=src $(PYTHON) -m portfolio_sim.cli run --db $(DB) --seed 42
	PYTHONPATH=src $(PYTHON) -m pytest

test:
	PYTHONPATH=src $(PYTHON) -m pytest -v

benchmark:
	@mkdir -p artifacts
	PYTHONPATH=src $(PYTHON) -m portfolio_sim.cli benchmark --runs 3 --seed 42

verify:
	PYTHONPATH=src $(PYTHON) -m portfolio_sim.cli verify --db $(DB)

clean:
	rm -rf artifacts .pytest_cache src/*.egg-info

docker-build:
	docker build -t yubi-portfolio-sim:latest .

docker-run: docker-build
	docker run --rm yubi-portfolio-sim:latest