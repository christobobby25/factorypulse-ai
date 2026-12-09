-- Local development only. On Azure, login principals are managed identities mapped to these group roles.
CREATE ROLE fp_app NOLOGIN NOBYPASSRLS;
CREATE ROLE fp_app_login LOGIN PASSWORD 'fp_app_dev' NOBYPASSRLS IN ROLE fp_app;
