init:
	pip install --upgrade pip
	pip install --editable '.[dev]'

test:
	pytest tests/

dist:
	python -m build

publish:
	python -m build
	twine upload dist/*
	rm -fr build dist *.egg-info
