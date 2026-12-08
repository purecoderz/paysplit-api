import os

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@localhost:5432/paysplit_test",
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-pytest-suite-32chars")
