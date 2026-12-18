export interface AdminOverview {
  total_calls: number;
  completed_calls: number;
  failed_calls: number;
  active_calls: number;
  scheduled_pending: number;
  opt_outs: number;
  active_alerts?: number;
  total_events: number;
  sandbox_only: boolean;
  teler_ready: boolean;
  marketplace_ready: boolean;
  scheduler_enabled: boolean;
  allowed_calling_hours_ist: string;
}

export interface AdminCallRecord {
  internal_call_id: string;
  provider_call_id: string | null;
  stream_id: string | null;
  to_number_masked: string;
  language: string;
  status: string;
  trigger_source: string;
  context_note: string | null;
  summary_text: string | null;
  duration_secs: number | null;
  error_message: string | null;
  is_sandbox: boolean;
  created_at: string;
  updated_at: string;
}

export interface AdminScheduledCall {
  job_id: string;
  to_number_masked: string;
  customer_name: string | null;
  language: string;
  scheduled_for: string;
  trigger_source: string;
  context_note: string | null;
  consent_granted: boolean;
  is_sandbox: boolean;
  status: string;
  linked_internal_call_id: string | null;
  error_message: string | null;
  created_at: string;
  updated_at: string;
}

export interface AdminActivityEvent {
  event_id: string;
  idempotency_key: string;
  event_type: string;
  customer_id: string;
  event_timestamp: string;
  received_at: string;
  status: string;
  call_initiated: boolean;
  policy_verified: boolean;
  consent_granted: boolean | null;
  opted_out: boolean | null;
  metadata_json: string;
}

export interface AdminOptOutEntry {
  phone_sha256: string;
  phone_masked: string;
  reason: string | null;
  created_at: string;
}

export interface AdminScheduleCreatePayload {
  to_number: string;
  customer_name?: string;
  language: string;
  context_note?: string;
  consent_granted: boolean;
  call_now: boolean;
  scheduled_for?: string;
  record?: boolean;
}

export interface AdminDealAlert {
  alert_id: string;
  to_number_masked: string;
  to_number_sha256: string;
  customer_name: string | null;
  language: string;
  query: string;
  category_slug: string | null;
  location: string | null;
  max_price: number | null;
  status: string;
  trigger_count: number;
  matched_product_id: string | null;
  matched_product_title: string | null;
  matched_price: number | null;
  matched_job_id: string | null;
  last_triggered_at: string | null;
  source: string;
  created_at: string;
  updated_at: string;
}

export interface AdminDealAlertCreatePayload {
  to_number: string;
  query: string;
  customer_name?: string;
  language: string;
  category_slug?: string;
  location?: string;
  max_price?: number;
}
