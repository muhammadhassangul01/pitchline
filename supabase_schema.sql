CREATE TABLE IF NOT EXISTS public.pitches (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    room_id uuid NOT NULL,
    founder_id uuid NOT NULL,
    pin text NOT NULL CHECK (pin ~ '^[0-9]{4}$'),
    startup_summary text NOT NULL,
    valuation bigint NOT NULL CHECK (valuation >= 0),
    deal_meter integer NOT NULL CHECK (deal_meter BETWEEN 0 AND 100),
    verdict text NOT NULL CHECK (verdict IN ('FUNDED', 'NOT FUNDED')),
    red_flags jsonb NOT NULL DEFAULT '[]'::jsonb,
    green_flags jsonb NOT NULL DEFAULT '[]'::jsonb,
    active_shark smallint NOT NULL CHECK (active_shark IN (1, 2)),
    caller_phone text,
    caller_memory text,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.pitches
    ADD COLUMN IF NOT EXISTS room_id uuid,
    ADD COLUMN IF NOT EXISTS founder_id uuid,
    ADD COLUMN IF NOT EXISTS caller_phone text,
    ADD COLUMN IF NOT EXISTS caller_memory text;

CREATE UNIQUE INDEX IF NOT EXISTS pitches_room_id_key
    ON public.pitches (room_id)
    WHERE room_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS pitches_caller_phone_created_at_idx
    ON public.pitches (caller_phone, created_at DESC)
    WHERE caller_phone IS NOT NULL;
