"""Shipped migrations, bundled with the package so a pip/uvx install can migrate.

``postgres/NNNN_*.sql`` is the schema stage (run by ``migrate.py`` before the new code
serves). ``post_deploy/`` holds the ledgered data stage (run by ``post_deploy.py``
after it serves).
"""
