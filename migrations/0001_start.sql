-- Sanad: the whole schema. Every table of a customer carries workspace_id.
-- Sources, conversations and gaps also have a number inside their workspace. Stored answers refer to
-- sources by that number, so a workspace can be copied (the demo) with plain INSERT ... SELECT.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE account (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email         text NOT NULL,
  name          text NOT NULL,
  password_hash text,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX account_email ON account (lower(email));

CREATE TABLE session (
  token_hash   text PRIMARY KEY,
  account_id   uuid NOT NULL REFERENCES account ON DELETE CASCADE,
  user_agent   text NOT NULL DEFAULT '',
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL
);
CREATE INDEX session_account ON session (account_id);

CREATE TABLE workspace (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name            text NOT NULL,
  kind            text NOT NULL DEFAULT 'own' CHECK (kind IN ('own', 'demo', 'template')),
  plan            text NOT NULL DEFAULT 'free' CHECK (plan IN ('free', 'team', 'business')),
  utc_offset_min  integer NOT NULL DEFAULT 330 CHECK (utc_offset_min BETWEEN -720 AND 840),
  retention_days  integer CHECK (retention_days BETWEEN 1 AND 3650),
  source_no       integer NOT NULL DEFAULT 0,
  conversation_no integer NOT NULL DEFAULT 0,
  gap_no          integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL DEFAULT now(),
  expires_at      timestamptz
);
CREATE INDEX workspace_expires ON workspace (expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE member (
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  account_id   uuid NOT NULL REFERENCES account ON DELETE CASCADE,
  role         text NOT NULL CHECK (role IN ('owner', 'admin', 'agent', 'viewer')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (workspace_id, account_id)
);
CREATE INDEX member_account ON member (account_id);

CREATE TABLE invite (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  token_hash   text NOT NULL UNIQUE,
  email        text NOT NULL,
  role         text NOT NULL CHECK (role IN ('admin', 'agent', 'viewer')),
  invited_by   uuid REFERENCES account ON DELETE SET NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  accepted_at  timestamptz
);
CREATE INDEX invite_workspace ON invite (workspace_id);

CREATE TABLE bot (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  public_key    text NOT NULL UNIQUE,
  name          text NOT NULL,
  purpose       text NOT NULL DEFAULT 'public' CHECK (purpose IN ('public', 'internal')),
  enabled       boolean NOT NULL DEFAULT true,
  strictness    text NOT NULL DEFAULT 'balanced' CHECK (strictness IN ('careful', 'balanced', 'helpful')),
  instructions  text NOT NULL DEFAULT '',
  greeting      text NOT NULL DEFAULT '',
  suggestions   jsonb NOT NULL DEFAULT '[]',
  look          jsonb NOT NULL DEFAULT '{}',
  contact       jsonb NOT NULL DEFAULT '{}',
  allowed_sites text[] NOT NULL DEFAULT '{}',
  exam_auto     boolean NOT NULL DEFAULT false,  -- run the exam again whenever the knowledge changes
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX bot_workspace ON bot (workspace_id);

-- Where the chat has been seen. Tells the owner that the embed code works.
CREATE TABLE bot_site (
  bot_id       uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  origin       text NOT NULL,
  allowed      boolean NOT NULL DEFAULT true,
  opens        integer NOT NULL DEFAULT 1,
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (bot_id, origin)
);

-- Files and pictures of pages, stored once per content.
CREATE TABLE blob (
  sha        text PRIMARY KEY,
  media_type text NOT NULL,
  size       integer NOT NULL,
  data       bytea NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE source (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id     uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id           uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  no               integer NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('pdf', 'docx', 'html', 'md', 'txt', 'sheet', 'site', 'qa')),
  title            text NOT NULL,
  file_name        text,
  url              text,
  file_sha         text REFERENCES blob,
  size             integer NOT NULL DEFAULT 0,
  language         text,
  open_to_visitors boolean NOT NULL DEFAULT true,
  status           text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'reading', 'learning', 'ready', 'failed')),
  progress         real NOT NULL DEFAULT 0,
  error            text,
  version          integer NOT NULL DEFAULT 0,
  pages            integer NOT NULL DEFAULT 0,
  sentences        integer NOT NULL DEFAULT 0,
  passages         integer NOT NULL DEFAULT 0,
  words            integer NOT NULL DEFAULT 0,
  muted            integer[] NOT NULL DEFAULT '{}',  -- numbers of sentences that are outdated
  refresh_days     integer CHECK (refresh_days BETWEEN 1 AND 90),
  added_by         uuid REFERENCES account ON DELETE SET NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  read_at          timestamptz,
  UNIQUE (workspace_id, no)
);
CREATE INDEX source_bot ON source (bot_id);
CREATE INDEX source_file ON source (file_sha);

-- What the source viewer shows. For PDF files `marks` holds the place of every word.
CREATE TABLE source_page (
  source_id    uuid NOT NULL REFERENCES source ON DELETE CASCADE,
  no           integer NOT NULL,
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  title        text NOT NULL DEFAULT '',
  url          text,
  width        real,
  height       real,
  image_sha    text REFERENCES blob,
  blocks       jsonb NOT NULL,
  marks        jsonb,
  PRIMARY KEY (source_id, no)
);
CREATE INDEX source_page_image ON source_page (image_sha);
CREATE INDEX source_page_workspace ON source_page (workspace_id);

CREATE TABLE passage (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id       uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  source_id    uuid NOT NULL REFERENCES source ON DELETE CASCADE,
  version      integer NOT NULL,
  live         boolean NOT NULL DEFAULT false,
  ord          integer NOT NULL,
  page_no      integer NOT NULL,
  heading      text NOT NULL DEFAULT '',
  sentences    jsonb NOT NULL,
  text         text NOT NULL,
  words        integer NOT NULL,
  lexemes      tsvector NOT NULL,
  embedding    vector(384) NOT NULL
);
CREATE INDEX passage_bot ON passage (bot_id) WHERE live;
CREATE INDEX passage_source ON passage (source_id);
CREATE INDEX passage_workspace ON passage (workspace_id);
CREATE INDEX passage_lexemes ON passage USING gin (lexemes);

-- Answers that people wrote themselves. They are read like any other source.
CREATE TABLE qa (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  source_id    uuid NOT NULL REFERENCES source ON DELETE CASCADE,
  question     text NOT NULL,
  answer       text NOT NULL,
  written_by   uuid REFERENCES account ON DELETE SET NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX qa_source ON qa (source_id, created_at);
CREATE INDEX qa_workspace ON qa (workspace_id);

CREATE TABLE conversation (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id          uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  no              integer NOT NULL,
  channel         text NOT NULL DEFAULT 'widget' CHECK (channel IN ('widget', 'playground', 'api')),
  status          text NOT NULL DEFAULT 'bot' CHECK (status IN ('bot', 'waiting', 'person', 'closed')),
  visitor_hash    text NOT NULL DEFAULT '',
  visitor_name    text NOT NULL DEFAULT '',
  visitor_email   text NOT NULL DEFAULT '',
  origin          text NOT NULL DEFAULT '',
  page_url        text NOT NULL DEFAULT '',
  language        text NOT NULL DEFAULT 'en',
  subject         text NOT NULL DEFAULT '',
  assigned_to     uuid REFERENCES account ON DELETE SET NULL,
  questions       integer NOT NULL DEFAULT 0,
  unknowns        integer NOT NULL DEFAULT 0,
  rating          smallint,
  unread          boolean NOT NULL DEFAULT false,
  waiting_since   timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now(),
  last_message_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (workspace_id, no)
);
CREATE INDEX conversation_recent ON conversation (workspace_id, bot_id, last_message_at DESC);
CREATE INDEX conversation_visitor ON conversation (bot_id, visitor_hash);

CREATE TABLE message (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  conversation_id uuid NOT NULL REFERENCES conversation ON DELETE CASCADE,
  bot_id          uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  seq             integer NOT NULL,
  role            text NOT NULL CHECK (role IN ('visitor', 'bot', 'person', 'note', 'event')),
  author_id       uuid REFERENCES account ON DELETE SET NULL,
  author_name     text NOT NULL DEFAULT '',
  text            text NOT NULL,
  language        text NOT NULL DEFAULT 'en',
  parts           jsonb NOT NULL DEFAULT '[]',
  citations       jsonb NOT NULL DEFAULT '[]',
  outcome         text CHECK (outcome IN ('answered', 'partly', 'unknown', 'disagree', 'chat', 'handoff')),
  writer          text CHECK (writer IN ('claude', 'quote', 'phrase', 'person')),
  rating          smallint CHECK (rating IN (-1, 1)),
  rating_note     text NOT NULL DEFAULT '',
  trace           jsonb,
  ms              integer,
  tokens_in       integer NOT NULL DEFAULT 0,
  tokens_out      integer NOT NULL DEFAULT 0,
  cost_usd        numeric(12, 6) NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (conversation_id, seq)
);
CREATE INDEX message_bot_day ON message (workspace_id, bot_id, created_at) WHERE role = 'bot';

-- Questions that could not be answered, grouped by meaning.
CREATE TABLE gap (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id        uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  no            integer NOT NULL,
  question      text NOT NULL,
  language      text NOT NULL DEFAULT 'en',
  embedding     vector(384) NOT NULL,
  times         integer NOT NULL DEFAULT 1,
  status        text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'checking', 'answered', 'ignored')),
  closest       jsonb,
  qa_id         uuid REFERENCES qa ON DELETE SET NULL,
  first_asked_at timestamptz NOT NULL DEFAULT now(),
  last_asked_at timestamptz NOT NULL DEFAULT now(),
  settled_at    timestamptz,
  settled_by    uuid REFERENCES account ON DELETE SET NULL,
  UNIQUE (workspace_id, no)
);
CREATE INDEX gap_bot ON gap (bot_id, status);

CREATE TABLE gap_question (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  gap_id          uuid NOT NULL REFERENCES gap ON DELETE CASCADE,
  conversation_id uuid REFERENCES conversation ON DELETE SET NULL,
  question        text NOT NULL,
  language        text NOT NULL DEFAULT 'en',
  now_answered    boolean,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX gap_question_gap ON gap_question (gap_id);
CREATE INDEX gap_question_workspace ON gap_question (workspace_id);

-- Two sources that say different things about the same matter.
CREATE TABLE conflict (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id       uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  a_source     integer NOT NULL,
  a_sentence   integer NOT NULL,
  a_page       integer NOT NULL,
  a_quote      text NOT NULL,
  a_value      text NOT NULL,
  b_source     integer NOT NULL,
  b_sentence   integer NOT NULL,
  b_page       integer NOT NULL,
  b_quote      text NOT NULL,
  b_value      text NOT NULL,
  status       text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'settled', 'ignored')),
  outdated     text CHECK (outdated IN ('a', 'b')),
  settled_by   uuid REFERENCES account ON DELETE SET NULL,
  settled_at   timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (bot_id, a_source, a_sentence, b_source, b_sentence)
);
CREATE INDEX conflict_workspace ON conflict (workspace_id);

CREATE TABLE exam_question (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id       uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  ord          integer NOT NULL,
  question     text NOT NULL,
  language     text NOT NULL DEFAULT 'en',
  expect       text NOT NULL CHECK (expect IN ('answer', 'unknown')),
  must_say     text[] NOT NULL DEFAULT '{}',
  source_no    integer,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX exam_question_bot ON exam_question (bot_id, ord);
CREATE INDEX exam_question_workspace ON exam_question (workspace_id);

CREATE TABLE exam_run (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  bot_id       uuid NOT NULL REFERENCES bot ON DELETE CASCADE,
  no           integer NOT NULL,
  status       text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
  reason       text NOT NULL DEFAULT '',
  strictness   text NOT NULL,
  writer       text NOT NULL DEFAULT 'quote',
  total        integer NOT NULL DEFAULT 0,
  done         integer NOT NULL DEFAULT 0,
  passed       integer NOT NULL DEFAULT 0,
  started_by   uuid REFERENCES account ON DELETE SET NULL,
  started_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  UNIQUE (bot_id, no)
);
CREATE INDEX exam_run_workspace ON exam_run (workspace_id);

CREATE TABLE exam_result (
  run_id       uuid NOT NULL REFERENCES exam_run ON DELETE CASCADE,
  question_id  uuid NOT NULL REFERENCES exam_question ON DELETE CASCADE,
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  passed       boolean NOT NULL,
  outcome      text NOT NULL,
  why          text NOT NULL,
  text         text NOT NULL,
  sources      integer[] NOT NULL DEFAULT '{}',
  score        real,
  ms           integer NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, question_id)
);
CREATE INDEX exam_result_workspace ON exam_result (workspace_id);

CREATE TABLE api_key (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  name         text NOT NULL,
  hint         text NOT NULL,
  token_hash   text NOT NULL UNIQUE,
  created_by   uuid REFERENCES account ON DELETE SET NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at   timestamptz
);
CREATE INDEX api_key_workspace ON api_key (workspace_id);

CREATE TABLE webhook (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  url          text NOT NULL,
  secret       text NOT NULL,
  events       text[] NOT NULL,
  active       boolean NOT NULL DEFAULT true,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX webhook_workspace ON webhook (workspace_id);

CREATE TABLE webhook_delivery (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  webhook_id   uuid NOT NULL REFERENCES webhook ON DELETE CASCADE,
  event        text NOT NULL,
  payload      jsonb NOT NULL,
  attempts     integer NOT NULL DEFAULT 0,
  status       integer,
  error        text,
  ms           integer,
  created_at   timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz
);
CREATE INDEX webhook_delivery_recent ON webhook_delivery (webhook_id, created_at DESC);
CREATE INDEX webhook_delivery_workspace ON webhook_delivery (workspace_id);

CREATE TABLE audit (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspace ON DELETE CASCADE,
  account_id   uuid REFERENCES account ON DELETE SET NULL,
  who          text NOT NULL,
  action       text NOT NULL,
  target       text NOT NULL DEFAULT '',
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_recent ON audit (workspace_id, id DESC);

CREATE TABLE job (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind         text NOT NULL,
  payload      jsonb NOT NULL DEFAULT '{}',
  dedupe       text,
  status       text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'dead')),
  attempts     integer NOT NULL DEFAULT 0,
  max_attempts integer NOT NULL DEFAULT 4,
  run_at       timestamptz NOT NULL DEFAULT now(),
  locked_by    text,
  lease_until  timestamptz,
  last_error   text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz
);
CREATE INDEX job_due ON job (run_at) WHERE status IN ('queued', 'running');
CREATE UNIQUE INDEX job_dedupe ON job (dedupe) WHERE status IN ('queued', 'running');

-- What an installation remembers about itself, such as which demo it has loaded.
CREATE TABLE setting (
  name  text PRIMARY KEY,
  value text NOT NULL
);
