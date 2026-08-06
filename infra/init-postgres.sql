-- Abhee Vaani V2 - PostgreSQL Initialization
-- Enable required extensions

-- pgvector for long-term memory embeddings
CREATE EXTENSION IF NOT EXISTS vector;

-- uuid-ossp for UUID generation
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- Initial schema will be created by migrations in Phase 2-3
-- This file only enables extensions needed at database creation time
