// Build backend base URL with optional port. Default host points to production API.
const BACKEND_HOST = process.env.REACT_APP_BACKEND_HOST || "https://api.code4me.me";
const BACKEND_PORT = Number(process.env.REACT_APP_BACKEND_PORT || 0);
export const BASE_URL = (() => {
  const host = BACKEND_HOST.replace(/\/$/, "");
  return BACKEND_PORT > 0 ? `${host}:${BACKEND_PORT}` : host;
})();

const API_ORIGIN = () =>
  `${process.env.REACT_APP_BACKEND_HOST}:${process.env.REACT_APP_BACKEND_PORT}`;

// Intercept fetch calls globally to normalize backend URLs (host/port + trailing slash)
const __origFetch = typeof window !== "undefined" ? window.fetch : undefined;
if (__origFetch) {
  const PREFIX = API_ORIGIN();
  window.fetch = (input, init) => {
    try {
      if (typeof input === "string") {
        let urlStr = input;
        if (PREFIX && urlStr.startsWith(PREFIX)) {
          urlStr = BASE_URL + urlStr.substring(PREFIX.length);
        }
        try {
          const u = new URL(urlStr);
          if (u.pathname.startsWith("/api/") && u.pathname !== "/api" && u.pathname.endsWith("/")) {
            u.pathname = u.pathname.replace(/\/+$/, "");
            urlStr = u.toString();
          }
        } catch (_) {
          // relative path
        }
        input = urlStr;
      }
    } catch (_) {
      // no-op
    }
    return __origFetch(input, init);
  };
}

// Safely parse a fetch Response into JSON if possible; otherwise return text fallback
const parseResponseSafe = async (response) => {
  try {
    const clone = response.clone();
    const ct = clone.headers.get("content-type") || "";
    if (ct.toLowerCase().includes("application/json")) {
      return await clone.json();
    }
  } catch (_) {
    // ignore
  }
  try {
    const text = await response.clone().text();
    if (text && text.trim()) return { message: text };
  } catch (_) {
    // ignore
  }
  return null;
};

// Normalize FastAPI error payloads so no raw object/array ever reaches JSX.
const normalizeErrorEntries = (payload) => {
  if (!payload || typeof payload !== "object") return [];
  const detail = payload.detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      if (typeof item === "string") return { field: "", message: item, code: "" };
      const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
      return {
        field: item.field || loc || "",
        message: item.msg || item.message || "",
        code: item.code || item.type || "",
        severity: item.severity,
      };
    });
  }
  if (Array.isArray(payload.errors)) return payload.errors;
  if (detail && typeof detail === "object") {
    return [
      {
        field: detail.field || "",
        message: detail.message || detail.msg || detail.reason || "",
        code: detail.code || "",
        severity: detail.severity,
      },
    ];
  }
  return [];
};

const summarizeValidationErrors = (errors) =>
  errors
    .slice(0, 3)
    .map((error) => {
      if (typeof error === "string") return error;
      return `${error.field || error.code || "protocol"}: ${error.message || ""}`.trim();
    })
    .join("; ");

const normalizeRequestError = (payload, response) => {
  const detail = payload ? payload.detail : undefined;
  const errors = normalizeErrorEntries(payload);
  const detailObject =
    detail && typeof detail === "object" && !Array.isArray(detail) ? detail : null;
  const typedCode =
    (detailObject && detailObject.code) ||
    (payload && payload.code) ||
    errors.find((entry) => entry && entry.code)?.code ||
    "";
  const detailMessage =
    (typeof detail === "string" && detail) ||
    (detailObject && (detailObject.message || detailObject.code || detailObject.reason)) ||
    (payload && payload.message) ||
    "";
  const error =
    detailMessage ||
    (errors.length
      ? summarizeValidationErrors(errors)
      : `${response.status}: ${response.statusText}`);
  return { code: typedCode, error, errors, status: response.status };
};

// Single shared JSON/multipart request helper backing all API modules.
const apiRequest = async (
  path,
  { method = "GET", body, formData, label, fallbackError, parseSafe = false } = {},
) => {
  try {
    const init = { method, credentials: "include" };
    if (formData !== undefined) {
      init.body = formData;
    } else {
      init.headers = { "Content-Type": "application/json" };
      if (body !== undefined) init.body = JSON.stringify(body);
    }
    const response = await fetch(`${API_ORIGIN()}${path}`, init);
    const payload =
      response.status === 204
        ? {}
        : parseSafe
          ? await parseResponseSafe(response)
          : await response.json().catch(() => ({}));
    if (!response.ok) {
      return { ok: false, ...normalizeRequestError(payload, response) };
    }
    return { ok: true, data: payload, status: response.status };
  } catch (e) {
    console.error(`Error ${label || path}:`, e);
    return {
      ok: false,
      code: "",
      error: fallbackError || `Failed to ${label || "complete request"}`,
      status: null,
      errors: [],
    };
  }
};

const UNEXPECTED_ERROR = "An unexpected error occurred. Please try again.";
const enc = encodeURIComponent;

// ── Auth & Account ──────────────────────────────────────────────────────────

export const createUser = async ({ name, email, password }) => {
  const res = await apiRequest("/api/user/create/", {
    method: "POST",
    body: { name, email, password, config_id: 1 },
    label: "creating user",
    fallbackError: UNEXPECTED_ERROR,
  });
  return res.ok
    ? { ok: true, message: res.data?.message, user_id: res.data?.user_id }
    : { ok: false, error: res.error };
};

export const authenticateUser = async ({ email, password }) => {
  const res = await apiRequest("/api/user/authenticate/", {
    method: "POST",
    body: { email, password },
    label: "authenticating user",
    fallbackError: UNEXPECTED_ERROR,
    parseSafe: true,
  });
  if (!res.ok) return { ok: false, error: res.error };
  if (!res.data || typeof res.data !== "object") {
    return { ok: false, error: "Empty or invalid server response." };
  }
  return { ok: true, message: res.data.message, user: res.data.user, config: res.data.config };
};

export const getCurrentUser = async () => {
  const res = await apiRequest("/api/user/get/", {
    label: "getting current user",
    fallbackError: UNEXPECTED_ERROR,
  });
  return res.ok
    ? { ok: true, user: res.data?.user, config: res.data?.config }
    : { ok: false, error: res.error };
};

export const checkVerificationStatus = async () => {
  const res = await apiRequest("/api/user/verify/check/", {
    label: "checking verification status",
    fallbackError: UNEXPECTED_ERROR,
  });
  return res.ok
    ? { ok: true, verified: res.data?.user_is_verified }
    : { ok: false, error: res.error };
};

export const resendVerificationEmail = async () => {
  const res = await apiRequest("/api/user/verify/resend/", {
    method: "POST",
    label: "resending verification email",
    fallbackError: UNEXPECTED_ERROR,
  });
  return res.ok
    ? { ok: true, message: res.data?.message || "Verification email request queued" }
    : { ok: false, error: res.error };
};

export const logoutUser = async () => {
  const res = await apiRequest("/api/session/deactivate/", {
    method: "PUT",
    label: "logging out",
    fallbackError: "Network error during logout",
  });
  return res.ok
    ? { ok: true, message: "Session deactivated successfully" }
    : { ok: false, error: res.error, status: res.status };
};

// ── Agent Analytics ─────────────────────────────────────────────────────────

export const getAgentOverview = (params = {}) =>
  apiRequest(`/api/analytics/agents/overview?${new URLSearchParams(params)}`, {
    label: "fetching agent analytics",
    fallbackError: UNEXPECTED_ERROR,
  });

export const getAgentRunDetail = (taskId) =>
  apiRequest(`/api/analytics/agents/runs/${enc(taskId)}`, {
    label: "load agent run detail",
    fallbackError: "Failed to load agent run detail",
  });

// ── Admin-Only Config Management ────────────────────────────────────────────

export const listConfigs = async () => {
  const res = await apiRequest("/api/config/", { label: "load configs" });
  return res.ok ? { ok: true, data: res.data?.configs || [] } : res;
};

export const getConfigById = (configId) =>
  apiRequest(`/api/config/${configId}`, { label: "get config" });

export const createConfigApi = (configData) =>
  apiRequest("/api/config/", {
    method: "POST",
    body: { config_data: configData },
    label: "create config",
  });

export const updateConfigApi = (configId, configData) =>
  apiRequest(`/api/config/${configId}`, {
    method: "PUT",
    body: { config_data: configData },
    label: "update config",
  });

export const deleteConfigApi = (configId) =>
  apiRequest(`/api/config/${configId}`, { method: "DELETE", label: "delete config" });

export const getLanguagesMapping = () =>
  apiRequest("/api/config/languages", { label: "load languages" });

export const getAvailableModels = async () => {
  const res = await apiRequest("/api/config/models", { label: "load models" });
  return res.ok ? { ok: true, data: res.data?.models || [] } : res;
};

export const validateHuggingFaceModel = async (name) => {
  if (!name || !name.trim()) return { ok: true, exists: false };
  const res = await apiRequest(`/api/config/models/validate?name=${enc(name)}`, {
    label: "validate HF model",
    fallbackError: "Validation failed",
  });
  return res.ok
    ? { ok: true, exists: !!res.data?.exists, status_code: res.data?.status_code, error: res.data?.error }
    : res;
};

// ── Agent Subsystem ─────────────────────────────────────────────────────────

const agentRequest = (path, opts) => apiRequest(`/api/agent${path}`, opts);

export const getAgentProfiles = async () => {
  const result = await agentRequest("/profiles", { label: "load agent profiles" });
  return result.ok ? { ok: true, data: result.data.profiles || [] } : result;
};

export const createAgentProfile = (profile) =>
  agentRequest("/profiles", { method: "POST", body: profile, label: "create agent profile" });

export const updateAgentProfile = (profileId, profile) =>
  agentRequest(`/profiles/${profileId}`, { method: "PUT", body: profile, label: "update agent profile" });

export const deleteAgentProfile = (profileId) =>
  agentRequest(`/profiles/${profileId}`, { method: "DELETE", label: "delete agent profile" });

export const getAgentAvailableTools = async (frameworkVersion) => {
  const query = frameworkVersion ? `?framework_version=${enc(frameworkVersion)}` : "";
  const result = await agentRequest(`/available-tools${query}`, { label: "load available agent tools" });
  return result.ok
    ? { ok: true, data: { tools: result.data.tools || [], frameworks: result.data.frameworks || [] } }
    : result;
};

// ── Research Control Plane ──────────────────────────────────────────────────

export const researchRequest = (path, opts) => apiRequest(`/api/research${path}`, opts);

export const researchUpload = (path, formData, { label } = {}) =>
  apiRequest(`/api/research${path}`, { method: "POST", formData, label });

const RESEARCH_ENDPOINT_MISSING = (status) => status === 404 || status === 405;

export const createResearchStudy = ({
  name,
  description,
  startsAt,
  endsAt,
  telemetryPolicy,
  sessionPolicy,
  profileIds,
  defaultBudgetUsd,
  budgetWarningFraction,
  allowManualAssignment,
  consent,
} = {}) =>
  researchRequest("/studies", {
    method: "POST",
    body: {
      name,
      description: description ?? null,
      starts_at: startsAt || null,
      ends_at: endsAt || null,
      telemetry_policy: telemetryPolicy || {},
      session_policy: sessionPolicy || {},
      profile_ids: profileIds || [],
      default_budget_usd: defaultBudgetUsd ? String(defaultBudgetUsd) : null,
      ...(typeof budgetWarningFraction === "number"
        ? { budget_warning_fraction: budgetWarningFraction }
        : {}),
      allow_manual_assignment: !!allowManualAssignment,
      ...(consent ? { consent } : {}),
    },
    label: "create research study",
  });

export const listResearchStudies = async () => {
  const result = await researchRequest("/studies", { label: "load research studies" });
  if (result.ok) {
    const data = result.data || {};
    return { ok: true, data: data.studies || data || [] };
  }
  if (result.status === 403) {
    return {
      ok: false,
      forbidden: true,
      error: "Your account is not enabled for research. Ask an administrator to enable researcher access.",
    };
  }
  if (RESEARCH_ENDPOINT_MISSING(result.status)) {
    return {
      ok: false,
      missing: true,
      error: "The study-listing endpoint is not available on this server yet.",
    };
  }
  return result;
};

export const getResearchStudy = async (studyId) => {
  const result = await researchRequest(`/studies/${enc(studyId)}`, { label: "load research study" });
  return result.ok ? { ok: true, data: result.data.study || result.data } : result;
};

export const updateResearchStudyMetadata = (studyId, metadata) =>
  researchRequest(`/studies/${enc(studyId)}/metadata`, {
    method: "PATCH",
    body: metadata,
    label: "update study metadata",
  });

export const stopResearchStudy = (studyId, actor) =>
  researchRequest(`/studies/${enc(studyId)}/stop`, {
    method: "POST",
    body: { actor: actor ?? null },
    label: "stop research study",
  });

export const cloneResearchStudy = (studyId, { profileIds, defaultBudgetUsd } = {}) => {
  const body = {
    ...(Array.isArray(profileIds) && profileIds.length > 0 ? { profile_ids: profileIds } : {}),
    ...(defaultBudgetUsd ? { default_budget_usd: String(defaultBudgetUsd) } : {}),
  };
  return researchRequest(`/studies/${enc(studyId)}/clone`, {
    method: "POST",
    ...(Object.keys(body).length > 0 ? { body } : {}),
    label: "clone research study",
  });
};

export const changeEnrollmentAssignment = (studyId, enrollmentId, profileId) =>
  researchRequest(`/studies/${enc(studyId)}/enrollments/${enc(enrollmentId)}/assignment`, {
    method: "PUT",
    body: { profile_id: profileId },
    label: "change participant arm",
  });

export const revokeResearchEnrollment = (studyId, enrollmentId, actor) =>
  researchRequest(`/studies/${enc(studyId)}/enrollments/${enc(enrollmentId)}/revoke`, {
    method: "POST",
    body: { actor: actor ?? null },
    label: "revoke research enrollment",
  });

export const engageResearchKillSwitch = (studyId, reason) =>
  researchRequest("/operations/kill-switch", {
    method: "POST",
    body: { scope_kind: "STUDY", scope_id: studyId, reason },
    label: "engage study kill switch",
  });

export const releaseResearchKillSwitch = (switchId) =>
  researchRequest(`/operations/kill-switch/${enc(switchId)}/release`, {
    method: "POST",
    label: "release study kill switch",
  });

export const getResearchStudyJoinCode = async (studyId) => {
  const result = await researchRequest(`/studies/${enc(studyId)}`, { label: "load study join code" });
  if (result.ok) {
    const data = result.data.study || result.data || {};
    return { ok: true, join_code: data.join_code || "", status: data.research_status || "", study: data };
  }
  if (RESEARCH_ENDPOINT_MISSING(result.status)) {
    return {
      ok: false,
      missing: true,
      error: "The study join-code endpoint is not available on this server yet.",
    };
  }
  return result;
};

export const resolveResearchJoinCode = async (joinCode) => {
  const result = await researchRequest(`/join/${enc(joinCode)}`, { label: "resolve study join code" });
  if (result.ok) {
    const data = result.data || {};
    const study = data.study || {};
    const consent = data.consent || {};
    return {
      ok: true,
      data: {
        joinCode: data.join_code || joinCode,
        study: {
          studyId: study.study_id || "",
          name: study.name || "",
          description: study.description || "",
          researchStatus: study.research_status || study.researchStatus || "",
          joinability: study.joinability || study.joinability_status || "",
          status: study.status || "",
        },
        policyText: consent.text || consent.consent_text || data.consent_text || "",
        consentText: consent.text || consent.consent_text || data.consent_text || "",
        consent: {
          custom: consent.custom === true,
          document: consent.document || null,
          notice: consent.notice || consent.text || "",
          statements: Array.isArray(consent.statements) ? consent.statements : [],
          digest: consent.digest || "",
        },
      },
    };
  }
  if (RESEARCH_ENDPOINT_MISSING(result.status)) {
    return {
      ok: false,
      missing: true,
      error: "That join code could not be found, or the join service is not available on this server yet.",
    };
  }
  return result;
};

export const redeemResearchJoinCode = async (joinCode, acceptConsent, consent) => {
  const result = await researchRequest("/join", {
    method: "POST",
    body: {
      join_code: joinCode,
      accept_consent: !!acceptConsent,
      ...(consent && consent.digest ? { consent_digest: consent.digest } : {}),
      ...(consent && consent.statements ? { consent_statements: consent.statements } : {}),
    },
    label: "redeem study join code",
  });
  if (result.ok) {
    const data = result.data || {};
    return {
      ok: true,
      data: {
        enrollment_id: data.enrollment_id || "",
        study_id: data.study_id || "",
        assignment_id: data.assignment_id || "",
        agent_profile_id: data.agent_profile_id || "",
        status: data.status || "",
        created: data.created,
        reused: data.reused,
        ...(data.handoff && typeof data.handoff === "object" ? { handoff: data.handoff } : {}),
      },
    };
  }
  if (RESEARCH_ENDPOINT_MISSING(result.status)) {
    return {
      ok: false,
      missing: true,
      error: "That join code could not be redeemed, or the join service is not available on this server yet.",
    };
  }
  return result;
};

export const getMyResearchEnrollments = async () => {
  const result = await researchRequest("/participants/me", { label: "load my research enrollments" });
  if (result.ok) return { ok: true, data: (result.data || {}).enrollments || [] };
  if (RESEARCH_ENDPOINT_MISSING(result.status)) {
    return { ok: false, missing: true, error: "Your enrollment status is not available on this server yet." };
  }
  return result;
};

export const getStudyParticipantCoverage = async (studyId) => {
  const result = await researchRequest(`/operations/participants/coverage?study_id=${enc(studyId)}`, {
    label: "load study participant coverage",
  });
  if (result.ok) {
    const data = result.data || {};
    return { ok: true, data: { ...data, participants: Array.isArray(data.participants) ? data.participants : [] } };
  }
  if (result.status === 403) {
    return {
      ok: false,
      forbidden: true,
      code: result.code || "FORBIDDEN",
      status: 403,
      error: "Only the study owner or an administrator can view study participant coverage.",
    };
  }
  if (RESEARCH_ENDPOINT_MISSING(result.status)) {
    return { ok: false, missing: true, error: "Study participant coverage is not available on this server yet." };
  }
  return result;
};

const studyAnalyticsRequest = async (studyId, path, label) => {
  const result = await researchRequest(`/studies/${enc(studyId)}/analytics${path}`, { label });
  if (result.ok) return { ok: true, data: result.data || {} };
  if (result.status === 403) {
    return {
      ok: false,
      forbidden: true,
      status: 403,
      code: result.code || "FORBIDDEN_STUDY",
      error: "Only the study owner or an administrator can view study analytics.",
    };
  }
  if (result.status === 405) {
    return { ok: false, missing: true, error: "Study analytics are not available on this server yet." };
  }
  return result;
};

export const getStudyParticipants = (studyId) =>
  studyAnalyticsRequest(studyId, "/participants", "load study participants");

export const getStudyParticipantDashboard = (studyId, enrollmentId) =>
  studyAnalyticsRequest(studyId, `/participants/${enc(enrollmentId)}`, "load participant dashboard");

export const getStudyChatTrace = (studyId, enrollmentId, chatId, { cursor, limit } = {}) => {
  const params = new URLSearchParams({ chat_id: chatId });
  if (cursor) params.set("cursor", cursor);
  if (limit) params.set("limit", String(limit));
  return researchRequest(
    `/studies/${enc(studyId)}/enrollments/${enc(enrollmentId)}/trace?${params.toString()}`,
    { label: "load chat trace" },
  );
};

export const downloadStudyExport = async (
  studyId,
  { datasets = [], format = "csv", arms = [], participants = [], start, end, eventCategories = [], includeContent = false } = {},
) => {
  const params = new URLSearchParams({ format });
  datasets.forEach((d) => params.append("datasets", d));
  arms.forEach((a) => params.append("arm", a));
  participants.forEach((p) => params.append("participant", p));
  eventCategories.forEach((c) => params.append("event_categories", c));
  if (start) params.set("start", start);
  if (end) params.set("end", end);
  if (includeContent) params.set("include_content", "true");
  try {
    const response = await fetch(
      `${API_ORIGIN()}/api/research/studies/${enc(studyId)}/export?${params.toString()}`,
      { credentials: "include" },
    );
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      return { ok: false, ...normalizeRequestError(payload, response) };
    }
    const disposition = response.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="([^"]+)"/);
    return { ok: true, blob: await response.blob(), filename: match ? match[1] : "study-export.zip" };
  } catch (e) {
    console.error("Error exporting study data:", e);
    return { ok: false, error: "Failed to export the study data", status: null, errors: [] };
  }
};

export const getStudyAnalyticsSummary = (studyId, { start, end, arms = [], participants = [] } = {}) => {
  const params = new URLSearchParams();
  if (start) params.set("start", start);
  if (end) params.set("end", end);
  arms.forEach((a) => params.append("arm", a));
  participants.forEach((p) => params.append("participant", p));
  const query = params.toString() ? `?${params.toString()}` : "";
  return studyAnalyticsRequest(studyId, `/summary${query}`, "load study analytics");
};

export const getReleaseCatalogue = async () => {
  const result = await researchRequest("/agents/release-catalogue", { label: "load release catalogue" });
  return result.ok ? { ok: true, data: result.data.releases || [] } : result;
};

export const getAgentDistributions = async () => {
  const result = await researchRequest("/agents/distributions", { label: "load agent distributions" });
  return result.ok ? { ok: true, data: result.data.distributions || [] } : result;
};

export const getAgentDistribution = async (distributionId) => {
  const result = await researchRequest(`/agents/distributions/${enc(distributionId)}`, {
    label: "load agent distribution",
  });
  return result.ok ? { ok: true, data: result.data.distribution } : result;
};

export const getProviderConnections = async () => {
  const result = await researchRequest("/provider-connections", { label: "load provider connections" });
  return result.ok ? { ok: true, data: result.data.connections || [] } : result;
};

export const getAgentRelease = async (releaseId) => {
  const result = await researchRequest(`/agents/releases/${enc(releaseId)}`, { label: "load agent release" });
  return result.ok ? { ok: true, release: result.data.release, model: result.data.model } : result;
};

export const getResearchPackages = async (releaseId) => {
  const query = releaseId ? `?release_id=${enc(releaseId)}` : "";
  const result = await researchRequest(`/packages${query}`, { label: "load runtime packages" });
  return result.ok ? { ok: true, data: result.data.packages || [] } : result;
};

// ── Administrator Panel ─────────────────────────────────────────────────────

export const listAccounts = async ({
  limit = 100,
  offset = 0,
  q = "",
  role = "",
  enrollment = "",
  studyId = "",
} = {}) => {
  const params = new URLSearchParams();
  if (limit) params.set("limit", String(limit));
  if (offset) params.set("offset", String(offset));
  if (q && q.trim()) params.set("q", q.trim());
  if (role && role !== "all") params.set("role", role);
  if (enrollment && enrollment !== "any") params.set("enrollment", enrollment);
  if (studyId) params.set("study_id", studyId);
  const query = params.toString() ? `?${params.toString()}` : "";
  const result = await researchRequest(`/researchers${query}`, { label: "load accounts" });
  if (!result.ok) return result;
  return {
    ok: true,
    data: result.data.researchers || [],
    total: typeof result.data.total === "number" ? result.data.total : null,
    limit: result.data.limit ?? limit,
    offset: result.data.offset ?? offset,
    status: result.status,
  };
};

export const setResearcherEnabled = (userId, canResearch) =>
  researchRequest(`/researchers/${enc(userId)}`, {
    method: "PUT",
    body: { can_research: !!canResearch },
    label: "update researcher access",
  });

export const createProviderConnection = (connection) =>
  researchRequest("/provider-connections", {
    method: "POST",
    body: connection,
    label: "create provider connection",
  });

export const updateProviderConnection = (connectionId, connection) =>
  researchRequest(`/provider-connections/${enc(connectionId)}`, {
    method: "PUT",
    body: connection,
    label: "update provider connection",
  });

export const deleteProviderConnection = (connectionId) =>
  researchRequest(`/provider-connections/${enc(connectionId)}`, {
    method: "DELETE",
    label: "delete provider connection",
  });

export const listRegisteredReleases = async (agentId) => {
  const query = agentId ? `?agent_id=${enc(agentId)}` : "";
  const result = await researchRequest(`/agents/releases${query}`, { label: "load registered releases" });
  return result.ok ? { ok: true, data: result.data.releases || [], status: result.status } : result;
};

export const getRegisteredRelease = async (releaseId) => {
  const result = await researchRequest(`/agents/releases/${enc(releaseId)}`, {
    label: "load registered release",
  });
  return result.ok ? { ok: true, release: result.data.release, model: result.data.model } : result;
};

export const importAgentRelease = ({ manifest, archives } = {}) => {
  const form = new FormData();
  form.append("manifest", typeof manifest === "string" ? manifest : JSON.stringify(manifest ?? {}));
  (archives || []).forEach((file) => {
    if (file) form.append("archives", file, file.name);
  });
  return researchUpload("/agents/releases/import", form, { label: "import agent release" });
};

export const importAgentReleaseUrl = ({ manifest_url, archive_urls }) =>
  researchRequest("/agents/releases/import-url", {
    method: "POST",
    body: { manifest_url, archive_urls },
    label: "import release URLs",
  });

export const disableAgentRelease = (releaseId) =>
  researchRequest(`/agents/releases/${enc(releaseId)}/disable`, {
    method: "POST",
    label: "disable release",
  });

// ── Participant Budgets ─────────────────────────────────────────────────────

const studyBudgetPath = (studyId) => `/studies/${enc(studyId)}/budget`;
const enrollmentBudgetPath = (studyId, enrollmentId) =>
  `/studies/${enc(studyId)}/enrollments/${enc(enrollmentId)}/budget`;

const pageQuery = ({ limit, cursor } = {}) => {
  const params = new URLSearchParams();
  if (limit) params.set("limit", String(limit));
  if (cursor) params.set("cursor", cursor);
  const query = params.toString();
  return query ? `?${query}` : "";
};

export const getStudyBudget = (studyId) =>
  researchRequest(studyBudgetPath(studyId), { label: "load study budget" });

export const updateStudyBudget = (studyId, { defaultBudgetUsd, warningFraction } = {}) =>
  researchRequest(studyBudgetPath(studyId), {
    method: "PATCH",
    body: {
      ...(defaultBudgetUsd !== undefined && defaultBudgetUsd !== null
        ? { default_budget_usd: String(defaultBudgetUsd) }
        : {}),
      ...(typeof warningFraction === "number" ? { warning_fraction: warningFraction } : {}),
    },
    label: "update study budget",
  });

export const applyStudyDefaultBudget = (studyId, { reason, idempotencyKey } = {}) =>
  researchRequest(`${studyBudgetPath(studyId)}/apply-default`, {
    method: "POST",
    body: { reason, idempotency_key: idempotencyKey },
    label: "apply the default budget",
  });

export const getEnrollmentBudget = (studyId, enrollmentId) =>
  researchRequest(enrollmentBudgetPath(studyId, enrollmentId), { label: "load participant budget" });

export const adjustEnrollmentBudget = (
  studyId,
  enrollmentId,
  { kind, amountUsd, reason, idempotencyKey } = {},
) =>
  researchRequest(`${enrollmentBudgetPath(studyId, enrollmentId)}/adjustments`, {
    method: "POST",
    body: { kind, amount_usd: String(amountUsd), reason, idempotency_key: idempotencyKey },
    label: "adjust participant budget",
  });

export const getEnrollmentBudgetLedger = (studyId, enrollmentId, page) =>
  researchRequest(`${enrollmentBudgetPath(studyId, enrollmentId)}/ledger${pageQuery(page)}`, {
    label: "load participant budget ledger",
  });

export const getEnrollmentBudgetAdjustments = (studyId, enrollmentId, page) =>
  researchRequest(`${enrollmentBudgetPath(studyId, enrollmentId)}/adjustments${pageQuery(page)}`, {
    label: "load participant budget adjustments",
  });

// ── Account Privacy (Self-Service) ──────────────────────────────────────────

const userRequest = (path, opts) => apiRequest(`/api/user${path}`, opts);

export const getPrivacyStatus = () =>
  userRequest("/privacy", { label: "load your privacy settings" });

export const setDataCollection = (enabled) =>
  userRequest("/privacy/collection", {
    method: "PUT",
    body: { enabled: !!enabled },
    label: "change data collection",
  });

export const eraseMyData = () =>
  userRequest("/privacy/erase", { method: "POST", label: "erase your data" });

export const deleteMyAccount = () =>
  userRequest("/delete?delete_data=true", { method: "DELETE", label: "delete your account" });
