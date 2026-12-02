// All API calls to the FastAPI backend.

const API_BASE = import.meta.env.VITE_API_BASE !== undefined 
  ? import.meta.env.VITE_API_BASE 
  : (import.meta.env.DEV ? "http://localhost:8000" : "");

function authHeaders() {
  const token = localStorage.getItem("reflect_token");
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function apiFetch(url, options = {}) {
  const headers = { ...authHeaders(), ...options.headers };
  if (options.body instanceof FormData) {
    delete headers["Content-Type"];
    delete headers["content-type"];
  }
  let res;
  try {
    res = await fetch(`${API_BASE}${url}`, { ...options, headers });
  } catch (err) {
    console.error(`Network fetch failed for ${API_BASE}${url}:`, err);
    throw new Error(err.message || "Network request failed. Please check your connection.");
  }
  if (res.status === 401) {
    localStorage.removeItem("reflect_token");
    localStorage.removeItem("reflect_user");
    window.location.href = "/login";
    throw new Error("Session expired");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Request failed (${res.status})`);
  }
  if (res.status === 204) return null;
  return res.json();
}

// ── Auth ────────────────────────────────────────────────────────────────────

export async function loginWithGoogle(googleToken) {
  return apiFetch("/api/auth/google", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: googleToken }),
  });
}

export async function loginDev(email = "dev@reflect.local", name = "Developer") {
  return apiFetch("/api/auth/dev", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, name }),
  });
}

export async function getCurrentUser() {
  return apiFetch("/api/auth/me");
}

// ── Projects ────────────────────────────────────────────────────────────────

export async function createProject(data) {
  return apiFetch("/api/projects", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

export async function listProjects() {
  return apiFetch("/api/projects");
}

export async function getProject(projectId) {
  return apiFetch(`/api/projects/${projectId}`);
}

export async function updateProject(projectId, data) {
  return apiFetch(`/api/projects/${projectId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

export async function deleteProject(projectId) {
  return apiFetch(`/api/projects/${projectId}`, {
    method: "DELETE",
  });
}

// ── Sources ─────────────────────────────────────────────────────────────────

export async function uploadSource(projectId, file, description = "", containsImages = false) {
  const formData = new FormData();
  formData.append("file", file);
  if (description && description.trim()) {
    formData.append("description", description.trim());
  }
  formData.append("contains_images", containsImages ? "true" : "false");
  return apiFetch(`/api/projects/${projectId}/sources`, {
    method: "POST",
    body: formData,
  });
}

export async function listSources(projectId) {
  return apiFetch(`/api/projects/${projectId}/sources`);
}

export async function extractSources(projectId, skipSiteAnalysis = false) {
  const query = skipSiteAnalysis ? "?skip_site=true" : "";
  return apiFetch(`/api/projects/${projectId}/sources/extract${query}`, {
    method: "POST",
  });
}

export async function reparseSource(projectId, sourceId) {
  return apiFetch(`/api/projects/${projectId}/sources/${sourceId}/reparse`, {
    method: "POST",
  });
}

export async function cancelSourceExtraction(projectId) {
  return apiFetch(`/api/projects/${projectId}/sources/cancel`, {
    method: "POST",
  });
}

export async function updateSourceContent(projectId, sourceId, extractedText) {
  return apiFetch(`/api/projects/${projectId}/sources/${sourceId}/content`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ extracted_text: extractedText }),
  });
}

export async function approveSource(projectId, sourceId) {
  return apiFetch(`/api/projects/${projectId}/sources/${sourceId}/approve`, {
    method: "POST",
  });
}

export async function approveAllSources(projectId) {
  return apiFetch(`/api/projects/${projectId}/sources/approve-all`, {
    method: "POST",
  });
}

export async function deleteSource(projectId, sourceId) {
  return apiFetch(`/api/projects/${projectId}/sources/${sourceId}`, {
    method: "DELETE",
  });
}

export async function resetSourceVersion(projectId, sourceId) {
  return apiFetch(`/api/projects/${projectId}/sources/${sourceId}/reset-version`, {
    method: "POST",
  });
}

export async function resetVersion(projectId, version) {
  return apiFetch(`/api/projects/${projectId}/versions/${version}/reset`, {
    method: "POST",
  });
}


// ── Briefs ──────────────────────────────────────────────────────────────────

export async function analyzeBrief(projectId, sourceIds = null, customIdempotencyKey = null) {
  const body = sourceIds ? { source_ids: sourceIds } : {};
  const key = customIdempotencyKey || (typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `job_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`);
  return apiFetch(`/api/projects/${projectId}/brief/analyze`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": key,
    },
    body: JSON.stringify(body),
  });
}

export async function getBriefStatus(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief/status`);
}

export async function cancelBrief(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief/cancel`, {
    method: "POST",
  });
}

export async function getCurrentBrief(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief`);
}

export async function getBriefVersions(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief/versions`);
}

export async function getBriefById(projectId, briefId) {
  return apiFetch(`/api/projects/${projectId}/brief/${briefId}`);
}

export async function getBriefSummary(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief/summary`);
}

// ── Cards ───────────────────────────────────────────────────────────────────

export async function listCards(projectId, filters = {}) {
  const params = new URLSearchParams();
  if (filters.card_type) params.set("card_type", filters.card_type);
  if (filters.status) params.set("status", filters.status);
  if (filters.brief_id) params.set("brief_id", filters.brief_id);
  const qs = params.toString();
  return apiFetch(`/api/projects/${projectId}/brief/cards${qs ? "?" + qs : ""}`);
}

export async function createCard(projectId, data) {
  return apiFetch(`/api/projects/${projectId}/brief/cards`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

export async function updateCard(cardId, data) {
  return apiFetch(`/api/cards/${cardId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

export async function deleteCard(cardId) {
  return apiFetch(`/api/cards/${cardId}`, { method: "DELETE" });
}

export async function acceptCard(cardId) {
  return apiFetch(`/api/cards/${cardId}/accept`, { method: "POST" });
}

export async function rejectCard(cardId) {
  return apiFetch(`/api/cards/${cardId}/reject`, { method: "POST" });
}

export async function resolveCardReview(cardId, decision) {
  return apiFetch(`/api/cards/${cardId}/resolve-review`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision }),
  });
}

// ── Activities ──────────────────────────────────────────────────────────────

export async function listActivities(projectId = null, limit = 20) {
  const params = new URLSearchParams();
  if (projectId) params.set("project_id", projectId);
  if (limit) params.set("limit", limit);
  const qs = params.toString();
  return apiFetch(`/api/activities${qs ? "?" + qs : ""}`);
}

// ── AI Health ──────────────────────────────────────────────────────────────

export async function checkAiHealth() {
  try {
    return await apiFetch("/api/health/ai");
  } catch (err) {
    return { status: "unavailable", slow: true, healthy: false, message: "AI services are temporarily unavailable. Please try again later." };
  }
}

// ── Background Jobs & Notifications ────────────────────────────────────────

export async function getUnacknowledgedJobs() {
  return apiFetch("/api/jobs/unacknowledged");
}

export async function acknowledgeJobNotification(jobId) {
  return apiFetch(`/api/jobs/${jobId}/acknowledge`, { method: "POST" });
}

// -- Program Workspace --------------------------------------------------------

export async function getProgramSummary(projectId) {
  return apiFetch(`/api/projects/${projectId}/program`);
}

export async function dismissProgramV4ReviewItem(projectId, category, index) {
  return apiFetch(`/api/projects/${projectId}/program/v4/dismiss`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ category, index }),
  });
}

export async function listProgramItems(projectId, filters = {}) {
  const params = new URLSearchParams();
  if (filters.type) params.set('type', filters.type);
  if (filters.status) params.set('status', filters.status);
  if (filters.search) params.set('search', filters.search);
  const qs = params.toString();
  return apiFetch(`/api/projects/${projectId}/program/items${qs ? '?' + qs : ''}`);
}

export async function createProgramItem(projectId, data) {
  return apiFetch(`/api/projects/${projectId}/program/items`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function updateProgramItem(itemId, data) {
  return apiFetch(`/api/program/items/${itemId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function deleteProgramItem(itemId) {
  return apiFetch(`/api/program/items/${itemId}`, { method: 'DELETE' });
}

export async function resetProgramStatus(projectId) {
  return apiFetch(`/api/projects/${projectId}/program/status/reset`, { method: 'POST' });
}

export async function generateProgram(projectId, options = {}) {
  const body = (typeof options === 'object' && options !== null)
    ? options
    : (options ? { brief_version_id: options } : {});
  return apiFetch(`/api/projects/${projectId}/program/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

export async function listProgramQuestions(projectId, status = null) {
  const params = new URLSearchParams();
  if (status) params.set('status', status);
  const qs = params.toString();
  return apiFetch(`/api/projects/${projectId}/program/questions${qs ? '?' + qs : ''}`);
}

export async function updateProgramQuestion(questionId, data) {
  return apiFetch(`/api/program/questions/${questionId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function createProgramQuestion(projectId, data) {
  return apiFetch(`/api/projects/${projectId}/program/questions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function deleteProgramQuestion(questionId) {
  return apiFetch(`/api/program/questions/${questionId}`, {
    method: 'DELETE',
  });
}

export async function getBriefSourcesForItem(itemId, programVersionId = null) {
  const qs = programVersionId ? `?program_version_id=${encodeURIComponent(programVersionId)}` : '';
  return apiFetch(`/api/program/items/${itemId}/brief-sources${qs}`);
}

// -- Brief Version Management -------------------------------------------------

export async function getBriefVersionStatus(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief/version-status`);
}

export async function listPublishedBriefVersions(projectId, limit = 5) {
  return apiFetch(`/api/projects/${projectId}/brief/published?limit=${limit}`);
}

export async function getPublishedBriefVersion(projectId, versionId) {
  return apiFetch(`/api/projects/${projectId}/brief/published/${versionId}`);
}

export async function publishBrief(projectId) {
  return apiFetch(`/api/projects/${projectId}/brief/publish`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  });
}

// -- Program Version Management -----------------------------------------------

export async function listPublishedProgramVersions(projectId, limit = 5) {
  return apiFetch(`/api/projects/${projectId}/program/published?limit=${limit}`);
}

export async function getPublishedProgramVersion(projectId, versionId) {
  return apiFetch(`/api/projects/${projectId}/program/published/${versionId}`);
}

export async function publishProgram(projectId) {
  return apiFetch(`/api/projects/${projectId}/program/publish`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  });
}

// -- Admin Console API --------------------------------------------------------

export async function getAdminOverview() {
  return apiFetch('/api/admin/overview');
}

export async function getAdminUsers() {
  return apiFetch('/api/admin/users');
}

export async function updateAdminUserRole(userId, isAdmin) {
  return apiFetch(`/api/admin/users/${userId}/role`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ is_admin: isAdmin }),
  });
}

export async function deleteAdminUser(userId) {
  return apiFetch(`/api/admin/users/${userId}`, {
    method: 'DELETE',
  });
}

export async function getAdminProjects(params = {}) {
  const query = new URLSearchParams();
  if (params.search) query.append('search', params.search);
  if (params.sort_by) query.append('sort_by', params.sort_by);
  if (params.progression && params.progression !== 'all') query.append('progression', params.progression);
  if (params.owner_id) query.append('owner_id', params.owner_id);
  if (params.permission_filter && params.permission_filter !== 'all') query.append('permission_filter', params.permission_filter);
  const qStr = query.toString() ? `?${query.toString()}` : '';
  return apiFetch(`/api/admin/projects${qStr}`);
}

export async function getAdminProjectDetails(projectId) {
  return apiFetch(`/api/admin/projects/${projectId}`);
}

export async function updateAdminProject(projectId, updateData) {
  return apiFetch(`/api/admin/projects/${projectId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(updateData),
  });
}

export async function deleteAdminProject(projectId) {
  return apiFetch(`/api/admin/projects/${projectId}`, {
    method: 'DELETE',
  });
}

export async function getAdminPermissions(adminUserId = '', projectId = '') {
  const query = new URLSearchParams();
  if (adminUserId) query.append('admin_user_id', adminUserId);
  if (projectId) query.append('project_id', projectId);
  const qStr = query.toString() ? `?${query.toString()}` : '';
  return apiFetch(`/api/admin/permissions${qStr}`);
}

export async function assignAdminPermission(adminUserId, projectId, canRead, canEdit, canDelete) {
  return apiFetch('/api/admin/permissions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      admin_user_id: adminUserId,
      project_id: projectId,
      can_read: canRead,
      can_edit: canEdit,
      can_delete: canDelete,
    }),
  });
}

export async function revokeAdminPermission(permissionId) {
  return apiFetch(`/api/admin/permissions/${permissionId}`, {
    method: 'DELETE',
  });
}

export async function getAdminLogins(email = '', limit = 50, offset = 0) {
  const query = new URLSearchParams();
  if (email) query.append('email', email);
  if (limit) query.append('limit', limit);
  if (offset) query.append('offset', offset);
  const qStr = query.toString() ? `?${query.toString()}` : '';
  return apiFetch(`/api/admin/logins${qStr}`);
}

export async function getAdminJobs(status = '', limit = 50) {
  const query = new URLSearchParams();
  if (status) query.append('status', status);
  if (limit) query.append('limit', limit);
  const qStr = query.toString() ? `?${query.toString()}` : '';
  return apiFetch(`/api/admin/jobs${qStr}`);
}

export async function dismissAdminJob(jobId) {
  return apiFetch(`/api/admin/jobs/${jobId}/dismiss`, {
    method: 'POST',
  });
}

export async function getAdminHealth() {
  return apiFetch('/api/admin/health');
}

export async function getAdminAuditLogs(eventType = '', limit = 50, offset = 0) {
  const query = new URLSearchParams();
  if (eventType) query.append('event_type', eventType);
  if (limit) query.append('limit', limit);
  if (offset) query.append('offset', offset);
  const qStr = query.toString() ? `?${query.toString()}` : '';
  return apiFetch(`/api/admin/audit-logs${qStr}`);
}

// ── Context Knowledge System (Phase 1: Cultural Context) ────────────────────

export async function getProjectContext(projectId, knowledgeSetId = 'cultural_context') {
  return apiFetch(`/api/projects/${projectId}/context?knowledge_set_id=${encodeURIComponent(knowledgeSetId)}`);
}

export async function generateProjectContext(projectId, knowledgeSetId = 'cultural_context', payload = {}) {
  return apiFetch(`/api/projects/${projectId}/context/${knowledgeSetId}/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function getContextStatus(projectId) {
  return apiFetch(`/api/projects/${projectId}/context/status`);
}

export async function cancelContextJob(projectId) {
  return apiFetch(`/api/projects/${projectId}/context/cancel`, {
    method: 'POST',
  });
}

export async function modifyContextCard(projectId, cardId, payload) {
  return apiFetch(`/api/projects/${projectId}/context/cards/${cardId}/modify`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function addContextCardNote(projectId, cardId, note) {
  return apiFetch(`/api/projects/${projectId}/context/cards/${cardId}/notes`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ note }),
  });
}

export async function deleteContextCard(projectId, cardId) {
  return apiFetch(`/api/projects/${projectId}/context/cards/${cardId}`, {
    method: 'DELETE',
  });
}

export async function createManualContextCard(projectId, knowledgeSetId = 'cultural_context', payload) {
  return apiFetch(`/api/projects/${projectId}/context/${knowledgeSetId}/cards`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function confirmSplitContextCard(projectId, cardId, payload) {
  return apiFetch(`/api/projects/${projectId}/context/cards/${cardId}/split/confirm`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function updateContextCardPriority(projectId, cardId, priority) {
  return apiFetch(`/api/projects/${projectId}/context/cards/${cardId}/priority`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ priority }),
  });
}

export async function confirmContextLocation(projectId, location) {
  return apiFetch(`/api/projects/${projectId}/context/confirm-location`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ location }),
  });
}

