"""Test settings, set before the app is imported. The tests use their own
throwaway admin account (never a real password); real environment
variables and backend/.env don't change them."""

import os

os.environ["ADMIN_USERNAME"] = "test.admin"
os.environ["ADMIN_PASSWORD"] = "test-admin-pass"
os.environ["ADMIN_PASSWORD_HASH"] = ""
os.environ["APP_ENV"] = "development"
