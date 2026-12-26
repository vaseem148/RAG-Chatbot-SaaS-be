-- The search by meaning reads every vector of a bot. Out of the row, each one costs several extra reads.
-- Rows written before this change move when they are written again.
ALTER TABLE passage ALTER COLUMN embedding SET STORAGE MAIN;
