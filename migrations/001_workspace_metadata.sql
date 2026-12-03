-- Run once in the Supabase SQL editor before deploying this revision.
BEGIN;
ALTER TABLE public.organizations ADD COLUMN IF NOT EXISTS settings jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE public.people ADD COLUMN IF NOT EXISTS department text;
ALTER TABLE public.people ADD COLUMN IF NOT EXISTS role text;
ALTER TABLE public.people ADD COLUMN IF NOT EXISTS email text;
ALTER TABLE public.attendance_logs ADD COLUMN IF NOT EXISTS method text;
COMMIT;
