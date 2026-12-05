--
-- PostgreSQL database dump
--

-- Dumped from database version 16.9
-- Dumped by pg_dump version 16.9

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: audit_log_reject_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_log_reject_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            RAISE EXCEPTION 'audit_log is append-only (attempted % on %)', TG_OP, TG_TABLE_NAME;
        END;
        $$;


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: alembic_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.alembic_version (
    version_num character varying(32) NOT NULL
);


--
-- Name: audit_export_job; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_export_job (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    request_id uuid NOT NULL,
    status character varying(16) DEFAULT 'queued'::character varying NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    locked_at timestamp with time zone,
    locked_by character varying(120),
    error_code character varying(64),
    error_detail text,
    storage_key character varying(512),
    filename character varying(255),
    row_count integer,
    page_count integer,
    page_size integer,
    byte_size integer,
    content_sha256 character varying(64),
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    CONSTRAINT ck_job_attempts CHECK ((attempts >= 0)),
    CONSTRAINT ck_job_rows CHECK (((row_count IS NULL) OR (row_count >= 0))),
    CONSTRAINT ck_job_status CHECK (((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying, 'succeeded'::character varying, 'failed'::character varying])::text[])))
);


--
-- Name: audit_export_link; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_export_link (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    request_id uuid NOT NULL,
    nonce character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    download_limit integer DEFAULT 3 NOT NULL,
    download_count integer DEFAULT 0 NOT NULL,
    last_download_at timestamp with time zone,
    revoked_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    CONSTRAINT ck_link_count CHECK (((download_count >= 0) AND (download_count <= download_limit))),
    CONSTRAINT ck_link_expiry CHECK ((expires_at > created_at)),
    CONSTRAINT ck_link_limit CHECK ((download_limit > 0))
);


--
-- Name: audit_export_request; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_export_request (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    site_id uuid,
    request_no character varying(40) NOT NULL,
    created_by uuid NOT NULL,
    requester_name character varying(120) NOT NULL,
    reason text NOT NULL,
    range_from timestamp with time zone NOT NULL,
    range_to timestamp with time zone NOT NULL,
    status character varying(24) DEFAULT 'pending_approval'::character varying NOT NULL,
    decided_by uuid,
    decider_name character varying(120),
    decided_at timestamp with time zone,
    decision_note text,
    ready_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    CONSTRAINT ck_export_no_self_approval CHECK (((decided_by IS NULL) OR (decided_by <> created_by))),
    CONSTRAINT ck_export_range_order CHECK ((range_to > range_from)),
    CONSTRAINT ck_export_range_span CHECK ((range_to <= (range_from + '31 days'::interval))),
    CONSTRAINT ck_export_reason_len CHECK ((char_length(btrim(reason)) >= 10)),
    CONSTRAINT ck_export_reason_max CHECK ((char_length(reason) <= 500)),
    CONSTRAINT ck_export_status CHECK (((status)::text = ANY ((ARRAY['pending_approval'::character varying, 'approved'::character varying, 'rejected'::character varying, 'generating'::character varying, 'ready'::character varying, 'failed'::character varying])::text[])))
);


--
-- Name: audit_log_chain_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audit_log_chain_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: audit_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_log (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    site_id uuid,
    chain_seq bigint DEFAULT nextval('public.audit_log_chain_seq'::regclass) NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    actor_id uuid,
    actor_name character varying(120),
    action character varying(64) NOT NULL,
    target_type character varying(40) NOT NULL,
    target_id character varying(64),
    correlation_id uuid,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    prev_hash character varying(64),
    record_hash character varying(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    CONSTRAINT ck_audit_action CHECK ((char_length((action)::text) > 0))
);


--
-- Name: alembic_version alembic_version_pkc; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.alembic_version
    ADD CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num);


--
-- Name: audit_export_job audit_export_job_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_job
    ADD CONSTRAINT audit_export_job_pkey PRIMARY KEY (id);


--
-- Name: audit_export_link audit_export_link_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_link
    ADD CONSTRAINT audit_export_link_pkey PRIMARY KEY (id);


--
-- Name: audit_export_request audit_export_request_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_request
    ADD CONSTRAINT audit_export_request_pkey PRIMARY KEY (id);


--
-- Name: audit_log audit_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log
    ADD CONSTRAINT audit_log_pkey PRIMARY KEY (id);


--
-- Name: audit_export_request uq_audit_export_request_no; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_request
    ADD CONSTRAINT uq_audit_export_request_no UNIQUE (request_no);


--
-- Name: audit_export_job uq_export_job_request; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_job
    ADD CONSTRAINT uq_export_job_request UNIQUE (request_id);


--
-- Name: audit_export_link uq_export_link_request; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_link
    ADD CONSTRAINT uq_export_link_request UNIQUE (request_id);


--
-- Name: ix_audit_log_action; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_log_action ON public.audit_log USING btree (action);


--
-- Name: ix_audit_log_org_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_log_org_time ON public.audit_log USING btree (org_id, occurred_at);


--
-- Name: ix_audit_log_target; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_log_target ON public.audit_log USING btree (target_type, target_id);


--
-- Name: ix_export_org_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_export_org_created ON public.audit_export_request USING btree (org_id, created_at);


--
-- Name: ix_export_status_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_export_status_created ON public.audit_export_request USING btree (status, created_at);


--
-- Name: ix_job_status_locked; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_job_status_locked ON public.audit_export_job USING btree (status, locked_at);


--
-- Name: audit_log audit_log_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.audit_log_reject_mutation();


--
-- Name: audit_log audit_log_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.audit_log_reject_mutation();


--
-- Name: audit_export_job audit_export_job_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_job
    ADD CONSTRAINT audit_export_job_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.audit_export_request(id) ON DELETE RESTRICT;


--
-- Name: audit_export_link audit_export_link_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_export_link
    ADD CONSTRAINT audit_export_link_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.audit_export_request(id) ON DELETE RESTRICT;


--
-- PostgreSQL database dump complete
--

