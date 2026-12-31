/* ==========================================================================
   AeroFlow Dispatch Studio — Strict Domain & API Type Definitions
   ========================================================================== */

export type ReleaseDecision = "GO" | "CAUTION" | "NO-GO";
export type CheckStatus = "PASS" | "WARN" | "FAIL";
export type SignoffStatus = "DRAFT" | "DISPATCHER_SIGNED" | "JOINT_RELEASED";
export type PrincipalRole = "ADMIN" | "CHIEF_DISPATCHER" | "DISPATCHER" | "CAPTAIN" | "VIEWER";

export interface SocketMeta {
  color: string;
  label_zh: string;
  label_en?: string;
}

export interface NodePortSchema {
  name: string;
  type: string;
  label: string;
  optional?: boolean;
}

export interface ParamOption {
  value: string;
  label: string;
}

export interface NodeParamSchema {
  name: string;
  label: string;
  type: "string" | "text" | "number" | "boolean" | "select" | "textarea";
  default: unknown;
  min?: number;
  max?: number;
  step?: number;
  unit?: string;
  options?: ParamOption[];
}

export interface NodeSchema {
  node_type: string;
  title: string;
  subtitle: string;
  category: string;
  standard_ref: string;
  description: string;
  spec_notes: string[];
  widget?: string | null;
  is_modifier?: boolean;
  source_path?: string;
  code_sha256?: string;
  inputs: NodePortSchema[];
  outputs: NodePortSchema[];
  params: NodeParamSchema[];
}

export interface WorkflowNode {
  id: string;
  type: string;
  position: { x: number; y: number };
  params: Record<string, unknown>;
}

export interface WorkflowEdge {
  id: string;
  source: string;
  source_port: string;
  target: string;
  target_port: string;
}

export interface WorkflowDefinition {
  name: string;
  workflow_name?: string;
  description: string;
  reference_utc?: string;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
}

export interface WorkflowSummaryItem {
  id: string;
  name: string;
  description: string;
}

export interface HealthResponse {
  status: string;
  version: string;
  env: string;
  auth_required: boolean;
  rbac_enabled: boolean;
  allow_live_fetch: boolean;
  hot_reload_permitted?: boolean;
  node_count: number;
  storage_engine: string;
  kernel_sha256?: string;
}

export interface PrincipalInfo {
  user_id: string;
  name: string;
  role: PrincipalRole;
  license_no: string;
  airline_id?: string;
  auth_required?: boolean;
}

export interface KpiItem {
  k: string;
  v: string;
}

export interface ProvenanceEntry {
  node_id?: string;
  title?: string;
  provider: string;
  mode: string;
  status: string;
  fetched_at_utc?: string | null;
  observed_at_utc?: string | null;
  dataset_version?: string | null;
  content_sha256?: string | null;
  detail?: string | null;
}

export interface NodeExecutionResult {
  node_id: string;
  node_type: string;
  status: string;
  cache_hit: boolean;
  duration_ms: number;
  signature: string;
  summary: string;
  kpi: KpiItem[];
  outputs: Record<string, unknown>;
  ui?: Record<string, unknown> | null;
  provenance?: ProvenanceEntry | null;
}

export interface ExecutionTelemetry {
  executed_count: number;
  cached_count: number;
  total_evaluations?: number;
  coupled_iterations?: number;
  total_ms: number;
  audit_hash: string;
}

export interface ExecuteResponse {
  results: Record<string, NodeExecutionResult>;
  telemetry: ExecutionTelemetry;
  provenance_ledger: ProvenanceEntry[];
  reference_utc: string;
  code_manifest?: Record<string, unknown>;
}

export interface StreamExecutionEvent {
  event: "start" | "node_start" | "node_done" | "node_error" | "coupled_iteration" | "final" | "error";
  node_id?: string;
  node_type?: string;
  title?: string;
  phase?: string;
  index?: number;
  total?: number;
  total_nodes?: number;
  order?: string[];
  status?: string;
  cache_hit?: boolean;
  duration_ms?: number;
  summary?: string;
  kpi?: KpiItem[];
  iteration?: number;
  branch_id?: string;
  delta_tow_kg?: number;
  error?: string;
  detail?: string;
  status_code?: number;
  result?: ExecuteResponse;
}

export interface ComplianceCheck {
  code: string;
  title: string;
  clause: string;
  status: CheckStatus;
  detail: string;
}

export interface NavlogLeg {
  fix: string;
  phase: string;
  airway: string;
  path_terminator?: string;
  fir?: string;
  fl: number;
  trk: number;
  mag_trk?: number;
  mag_var?: number;
  tas: number;
  gs: number;
  wind_comp: number;
  wind_dir_deg?: number;
  wind_speed_kt?: number;
  oat_c?: number;
  mora_ft?: number;
  leg_nm: number;
  cum_nm?: number;
  rem_nm: number;
  leg_min: number;
  cum_min: number;
  leg_burn_kg: number;
  efob_kg: number;
  lat: number;
  lon: number;
}

export interface StepClimbPlan {
  step_climb_recommended: boolean;
  initial_fl: number;
  step_fl: number;
  step_at_frac: number | null;
  est_fuel_saved_kg: number;
  summary: string;
}

export interface EtpInfo {
  etp_pair: string;
  etp_dist_from_dep_nm: number;
  etp_divert_dist_nm: number;
  etp_frac: number;
  etp_lat: number;
  etp_lon: number;
  oei_tas_kt: number;
  oei_gs_back_kt: number;
  oei_gs_fwd_kt: number;
  etp_divert_min: number;
  oei_driftdown_ceiling_ft: number;
  max_enroute_mora_ft: number;
  required_clearance_ft: number;
  driftdown_terrain_ok: boolean;
  etops_rule_min: number;
  etops_required: boolean;
  etops_within_rule: boolean;
  etops_alternates?: Array<{ icao: string; lat: number; lon: number }>;
  cfs_fuel_required_kg: number;
  cfs_governing_scenario?: string;
  cfs_scenarios?: Record<string, number>;
  oxygen_escape_ok?: boolean;
}

export interface HazardCheck {
  restricted_hits: Array<{ id: string; name: string; segment: string; band: string }>;
  sigmet_hits: Array<{ id: string; fir: string; hazard: string; segment: string; band_ft: string; raw: string }>;
  airspace_clear: boolean;
  sigmet_clear: boolean;
}

export interface GeoPolygonFeature {
  id?: string;
  name?: string;
  hazard?: string;
  polygon?: Array<{ lat: number; lon: number }>;
}

export interface RunwayPerfUI {
  dep_icao: string;
  dest_icao: string;
  dep_surface: string;
  dest_surface: string;
  dep_rwycc?: number;
  dest_rwycc?: number;
  rwycc_prohibited?: boolean;
  selected_flap?: string;
  flex_temp_c?: number | null;
  v1_kt?: number;
  vr_kt?: number;
  v2_kt?: number;
  vmbe_mtow_kg?: number;
  tire_speed_mtow_kg?: number;
  dep_tora_m: number;
  req_toda_m: number;
  dest_lda_m: number;
  req_lda_m: number;
  dep_density_alt_ft: number;
  dest_density_alt_ft: number;
  fll_mtow_kg: number;
  climb_2seg_mtow_kg: number;
  obstacle_mtow_kg: number;
  est_2seg_grad_pct: number;
  req_obstacle_grad_pct: number;
  operational_mtow_kg: number;
  to_limiting_factor: string;
  lfl_mlw_kg: number;
  app_climb_mlw_kg: number;
  operational_mlw_kg: number;
  ldg_limiting_factor: string;
  contam_conflict: boolean;
}

export interface AirportGeoRef {
  icao: string;
  lat: number;
  lon: number;
}

export interface OFPReleaseUI {
  flight_no: string;
  generated_utc: string;
  reference_utc?: string;
  audit_hash?: string;
  code_manifest?: { kernel_sha256?: string; aeroflow_version?: string; python_version?: string };
  coupled_convergence?: {
    solver_mode?: string;
    branches_evaluated?: number;
    global_optimum_branch?: string;
    iterations: number;
    converged: boolean;
    delta_tow_kg: number;
    oscillation_detected?: boolean;
    selected_flap?: string | null;
    recommended_payload_reduction_kg?: number;
  } | null;
  decision: ReleaseDecision;
  verdict: string;
  dep_icao: string;
  dest_icao: string;
  altn_icao: string;
  altn2_icao?: string | null;
  takeoff_altn_icao?: string | null;
  governing_altn_icao?: string;
  dep?: AirportGeoRef;
  dest?: AirportGeoRef;
  altn?: AirportGeoRef;
  altn2?: AirportGeoRef | null;
  aircraft_code: string;
  registration: string;
  perf_model_source?: string;
  acr_pcr?: { aircraft_acr: number; runway_pcr: number; pcr_code: string; pavement_ok: boolean } | null;
  manifest_hash: string;
  wind_source: string;
  routing_algorithm?: string;
  routing_mode?: string;
  airway_spec?: string;
  sid?: { name: string; pbn: string } | null;
  star?: { name: string; pbn: string } | null;
  pbn_spec?: string;
  rvsm_capable?: boolean;
  airspace_system?: string;
  assigned_meters?: number;
  flight_level_label?: string;
  overflight_fee_usd?: number;
  atfm_delay_min?: number;
  firs_crossed?: string[];
  avoidance_applied?: boolean;
  airac?: { cycle: string; status: string; days_remaining?: number };
  cost_index: number;
  cruise_mach: number;
  effective_fl: number;
  step_climb?: StepClimbPlan | null;
  etp?: EtpInfo | null;
  hazards?: HazardCheck | null;
  sigmets_for_map?: GeoPolygonFeature[];
  restricted_for_map?: GeoPolygonFeature[];
  rwy_perf?: RunwayPerfUI | null;
  redispatch_enabled?: boolean;
  redispatch_dp?: { optimal_dp_fix?: string | null; fuel_saved_kg?: number; candidates_evaluated?: number } | null;
  redispatch_saved_kg?: number;
  tankering?: { recommended: boolean; tanker_fuel_kg: number; net_savings_usd: number } | null;
  eet_min: number;
  route_dist_nm: number;
  block_fuel_kg: number;
  trip_fuel_kg: number;
  fuel_density_kg_l?: number;
  block_fuel_volume_l?: number;
  max_tank_volume_l?: number;
  volume_limited?: boolean;
  underload_kg: number;
  tow_mac: number;
  mid_cruise_mac?: number;
  trim_tank_equipped?: boolean;
  trim_tank_max_transfer_kg?: number;
  stab_trim_units: number;
  active_mels: string[];
  checks: ComplianceCheck[];
  navlog: NavlogLeg[];
  ofp_text: string;
  icao_fpl?: string;
  aftn_message?: string;
  acars_uplink?: string;
  arinc633_xml?: string;
  fpl_items?: Record<string, string>;
  provenance_ledger?: ProvenanceEntry[];
}

export interface SignoffRecord {
  signoff_id?: string;
  role: "DISPATCHER" | "CAPTAIN";
  signer_id: string;
  signer_name: string;
  license_no: string;
  signed_at_utc: string;
  signature_sha256: string;
  signature_ed25519_b64?: string;
  key_fingerprint?: string;
  cert_serial_hex?: string;
  tsa_token_sha256?: string;
  tsa_mode?: string;
  attestation_level?: string;
  pki_verified?: boolean;
  pki_verification?: {
    pki_verified: boolean;
    x509_chain_ok?: boolean | null;
    ocsp_status?: string;
    crl_revoked?: boolean;
    rfc3161_ok?: boolean | null;
  };
  remarks: string;
}

export interface OverrideRecord {
  override_id: string;
  check_code: string;
  approver_name: string;
  approver_role: string;
  license_no: string;
  justification: string;
  key_fingerprint?: string;
  cert_serial_hex?: string;
  created_at_utc: string;
}

export interface FlightFollowingReport {
  report_id: string;
  reported_at_utc: string;
  reporter_id: string;
  fix_ident: string;
  actual_fl: number;
  actual_efob_kg: number;
  planned_efob_kg: number;
  fuel_delta_kg: number;
  eta_delta_min: number;
  redispatch_decision: string;
  status_flag: string;
  notes: string;
}

export interface PersistedReleaseSummary {
  release_id: string;
  airline_id?: string;
  flight_no: string;
  version: number;
  parent_release_id?: string | null;
  amendment_seq?: number;
  lifecycle_state?: string;
  dep_icao: string;
  dest_icao: string;
  decision: ReleaseDecision;
  status: SignoffStatus;
  valid_until_utc?: string | null;
  is_expired?: boolean;
  audit_hash: string;
  reference_utc: string | null;
  created_at_utc: string;
  created_by: string;
  signoffs: SignoffRecord[];
  overrides?: OverrideRecord[];
}

export interface LmcAmendmentRecord {
  lmc_id: string;
  airline_id?: string;
  release_id: string;
  pax_delta: number;
  cargo_delta_kg: number;
  zfw_delta_kg: number;
  new_zfw_kg: number;
  new_tow_kg: number;
  threshold_kg: number;
  actor_id: string;
  pic_reack_required: number | boolean;
  created_at_utc: string;
}

export interface FleetTimelineFlight {
  release_id: string;
  flight_no: string;
  aircraft_reg: string;
  dep_icao: string;
  dest_icao: string;
  altn_icao: string;
  dep_runway: string;
  dest_runway: string;
  version: number;
  decision: ReleaseDecision;
  status: SignoffStatus;
  lifecycle_state: string;
  std_utc_hr: number;
  duration_hr: number;
  eet_min: number;
  block_fuel_kg?: number | null;
  ctot_utc?: string | null;
  aftn_state: string;
  efb_status: string;
  reference_utc?: string | null;
  source: string;
}

export interface BlastRadiusImpactedFlight extends FleetTimelineFlight {
  impact_reasons: string[];
  recompute_recommended: boolean;
}

export interface BlastRadiusResponse {
  ok: boolean;
  airline_id: string;
  query: {
    airport_icao: string;
    runway_ident: string;
    aircraft_reg: string;
  };
  total_active_flights: number;
  impacted_count: number;
  impacted_flights: BlastRadiusImpactedFlight[];
}

export interface PersistedReleaseFull extends PersistedReleaseSummary {
  pki_all_verified?: boolean | null;
  code_manifest?: Record<string, unknown>;
  workflow: WorkflowDefinition;
  ofp_release: OFPReleaseUI;
  provenance_ledger: ProvenanceEntry[];
  flight_following?: FlightFollowingReport[];
  lmc_amendments?: LmcAmendmentRecord[];
  occ_events?: Array<{ event_id: string; source_system: string; event_type: string; created_at_utc: string }>;
}

export interface AuditEventRecord {
  event_id: string;
  airline_id?: string;
  created_at_utc: string;
  event_type: string;
  actor_id: string;
  actor_role: string;
  resource_id: string;
  summary: string;
  metadata?: Record<string, unknown>;
}

export interface ProviderResilienceTelemetry {
  provider: string;
  breaker: {
    name: string;
    state: string;
    consecutive_failures: number;
    failure_threshold: number;
    total_calls: number;
    total_failures: number;
    short_circuits: number;
  };
  rate_limiter: {
    name: string;
    available_tokens: number;
    capacity: number;
    rejected_count: number;
  };
  singleflight: {
    executed: number;
    coalesced: number;
  };
}
