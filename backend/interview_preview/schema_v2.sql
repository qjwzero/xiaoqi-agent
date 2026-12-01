CREATE TABLE IF NOT EXISTS schema_migrations (
  version INT PRIMARY KEY
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS app_state (
  id TINYINT PRIMARY KEY,
  index_version BIGINT NOT NULL DEFAULT 0,
  visitor_secret VARCHAR(64) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS folder (
  id CHAR(36) PRIMARY KEY,
  parent_id CHAR(36) NULL,
  parent_key CHAR(36) AS (COALESCE(parent_id, '')) STORED,
  name VARCHAR(120) NOT NULL,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  UNIQUE KEY unique_folder_name (parent_key, name),
  CONSTRAINT folder_parent FOREIGN KEY (parent_id) REFERENCES folder(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS document (
  id CHAR(36) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PRIMARY KEY,
  folder_id CHAR(36) NULL,
  filename VARCHAR(255) NOT NULL,
  storage_key CHAR(36) UNIQUE,
  file_type VARCHAR(8) NOT NULL,
  size_bytes BIGINT NOT NULL DEFAULT 0,
  sha256 CHAR(64),
  kind VARCHAR(12) NOT NULL DEFAULT 'general',
  project_name VARCHAR(120),
  status VARCHAR(16) NOT NULL,
  published BOOLEAN NOT NULL DEFAULT FALSE,
  error VARCHAR(255),
  lease_token CHAR(36),
  lease_until DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  KEY document_processing (status, lease_until, created_at),
  KEY document_folder (folder_id, created_at),
  CONSTRAINT document_folder_ref FOREIGN KEY (folder_id) REFERENCES folder(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS `user` (
  id CHAR(36) PRIMARY KEY,
  username VARCHAR(64) NOT NULL UNIQUE,
  password_hash VARCHAR(255) NOT NULL,
  active BOOLEAN NOT NULL DEFAULT TRUE,
  must_change_password BOOLEAN NOT NULL DEFAULT TRUE,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS `role` (
  id CHAR(36) PRIMARY KEY,
  code VARCHAR(48) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS resource (
  code VARCHAR(64) PRIMARY KEY,
  name VARCHAR(120) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS user_role (
  user_id CHAR(36) NOT NULL,
  role_id CHAR(36) NOT NULL,
  PRIMARY KEY (user_id, role_id),
  FOREIGN KEY (user_id) REFERENCES `user`(id),
  FOREIGN KEY (role_id) REFERENCES `role`(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS role_resource (
  role_id CHAR(36) NOT NULL,
  resource_code VARCHAR(64) NOT NULL,
  PRIMARY KEY (role_id, resource_code),
  FOREIGN KEY (role_id) REFERENCES `role`(id),
  FOREIGN KEY (resource_code) REFERENCES resource(code)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS auth_session (
  token_hash CHAR(64) PRIMARY KEY,
  user_id CHAR(36) NOT NULL,
  expires_at DATETIME(6) NOT NULL,
  revoked_at DATETIME(6),
  KEY auth_user (user_id, expires_at),
  FOREIGN KEY (user_id) REFERENCES `user`(id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS `session` (
  id CHAR(36) PRIMARY KEY,
  owner_user_id CHAR(36),
  visitor_key CHAR(64),
  title VARCHAR(160) NOT NULL,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  CHECK ((owner_user_id IS NOT NULL) <> (visitor_key IS NOT NULL)),
  FOREIGN KEY (owner_user_id) REFERENCES `user`(id),
  KEY session_user (owner_user_id, updated_at, id),
  KEY session_visitor (visitor_key, updated_at, id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS message (
  id CHAR(36) PRIMARY KEY,
  session_id CHAR(36) NOT NULL,
  turn_id CHAR(36) NOT NULL,
  seq BIGINT NOT NULL,
  role VARCHAR(12) NOT NULL,
  content TEXT NOT NULL,
  status VARCHAR(16) NOT NULL,
  result_status VARCHAR(28),
  sources JSON,
  error_code VARCHAR(60),
  lease_token CHAR(36),
  lease_until DATETIME(6),
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  FOREIGN KEY (session_id) REFERENCES `session`(id),
  UNIQUE KEY message_order (session_id, seq),
  UNIQUE KEY message_turn (session_id, turn_id, role)
) ENGINE=InnoDB;
