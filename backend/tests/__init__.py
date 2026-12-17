"""Test package.

Sets a JWT signing key before any test module imports the app. Production never
imports this package. setdefault leaves a real JWT_SECRET_KEY in the environment
untouched. There is still no fallback inside the application.
"""
import os

os.environ.setdefault("JWT_SECRET_KEY", "local-test-only")
