-- Local development only. On Azure, login principals are managed identities mapped to these group roles.
CREATE ROLE fp_app NOLOGIN NOBYPASSRLS;
CREATE ROLE fp_app_login LOGIN PASSWORD 'fp_app_dev' NOBYPASSRLS IN ROLE fp_app;
CREATE ROLE fp_worker NOLOGIN NOBYPASSRLS IN ROLE fp_app;
CREATE ROLE fp_worker_login LOGIN PASSWORD 'fp_worker_dev' NOBYPASSRLS IN ROLE fp_worker;
