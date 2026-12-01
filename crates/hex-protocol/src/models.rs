//! Strongly typed ACP JSON-RPC 2.0 protocol models for HEX Agent.

use serde::{Deserialize, Serialize};
use std::fmt;

// ---------------------------------------------------------------------------
// JSON-RPC 2.0 Core Types
// ---------------------------------------------------------------------------

/// JSON-RPC 2.0 Request ID (can be numeric or string).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(untagged)]
pub enum RequestId {
    Number(i64),
    String(String),
}

impl fmt::Display for RequestId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            RequestId::Number(n) => write!(f, "{}", n),
            RequestId::String(s) => write!(f, "{}", s),
        }
    }
}

impl From<i64> for RequestId {
    fn from(n: i64) -> Self {
        RequestId::Number(n)
    }
}

impl From<i32> for RequestId {
    fn from(n: i32) -> Self {
        RequestId::Number(n as i64)
    }
}

impl From<u64> for RequestId {
    fn from(n: u64) -> Self {
        RequestId::Number(n as i64)
    }
}

impl From<u32> for RequestId {
    fn from(n: u32) -> Self {
        RequestId::Number(n as i64)
    }
}

impl From<usize> for RequestId {
    fn from(n: usize) -> Self {
        RequestId::Number(n as i64)
    }
}

impl From<String> for RequestId {
    fn from(s: String) -> Self {
        RequestId::String(s)
    }
}

impl From<&str> for RequestId {
    fn from(s: &str) -> Self {
        RequestId::String(s.to_string())
    }
}

/// JSON-RPC 2.0 Request object.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JsonRpcRequest {
    pub jsonrpc: String,
    pub id: Option<RequestId>,
    pub method: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<serde_json::Value>,
}

impl JsonRpcRequest {
    pub fn new(
        id: impl Into<RequestId>,
        method: impl Into<String>,
        params: Option<serde_json::Value>,
    ) -> Self {
        Self {
            jsonrpc: "2.0".to_string(),
            id: Some(id.into()),
            method: method.into(),
            params,
        }
    }

    pub fn notification(method: impl Into<String>, params: Option<serde_json::Value>) -> Self {
        Self {
            jsonrpc: "2.0".to_string(),
            id: None,
            method: method.into(),
            params,
        }
    }
}

/// JSON-RPC 2.0 Response object.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JsonRpcResponse {
    pub jsonrpc: String,
    #[serde(default)]
    pub id: Option<RequestId>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<JsonRpcError>,
}

impl JsonRpcResponse {
    pub fn success(id: Option<RequestId>, result: serde_json::Value) -> Self {
        Self {
            jsonrpc: "2.0".to_string(),
            id,
            result: Some(result),
            error: None,
        }
    }

    pub fn error(id: Option<RequestId>, error: JsonRpcError) -> Self {
        Self {
            jsonrpc: "2.0".to_string(),
            id,
            result: None,
            error: Some(error),
        }
    }

    pub fn is_success(&self) -> bool {
        self.error.is_none() && self.result.is_some()
    }
}

/// JSON-RPC 2.0 Error object.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JsonRpcError {
    pub code: i64,
    pub message: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub data: Option<serde_json::Value>,
}

impl fmt::Display for JsonRpcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "JSON-RPC error {}: {}", self.code, self.message)
    }
}

impl std::error::Error for JsonRpcError {}

/// JSON-RPC 2.0 Notification object.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JsonRpcNotification {
    pub jsonrpc: String,
    pub method: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<serde_json::Value>,
}

// ---------------------------------------------------------------------------
// Roles, Messages & Content Blocks
// ---------------------------------------------------------------------------

/// Role of a participant in dialogue.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    User,
    Assistant,
    Tool,
    System,
}

impl fmt::Display for Role {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Role::User => write!(f, "user"),
            Role::Assistant => write!(f, "assistant"),
            Role::Tool => write!(f, "tool"),
            Role::System => write!(f, "system"),
        }
    }
}

/// Multimodal content block in ACP messages.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type")]
pub enum ContentBlock {
    #[serde(rename = "text")]
    Text { text: String },
    #[serde(rename = "image")]
    Image {
        data: String,
        #[serde(rename = "mimeType")]
        mime_type: String,
    },
    #[serde(rename = "resource")]
    Resource {
        uri: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        text: Option<String>,
    },
    #[serde(untagged)]
    Other(serde_json::Value),
}

impl ContentBlock {
    pub fn text(t: impl Into<String>) -> Self {
        ContentBlock::Text { text: t.into() }
    }

    pub fn as_text(&self) -> Option<&str> {
        match self {
            ContentBlock::Text { text } => Some(text),
            _ => None,
        }
    }
}

/// High-level conversational message.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Message {
    #[serde(default = "default_id")]
    pub id: String,
    pub role: Role,
    pub content: Vec<ContentBlock>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub timestamp: Option<f64>,
}

fn default_id() -> String {
    format!(
        "msg_{}",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis()
    )
}

impl Message {
    pub fn user(text: impl Into<String>) -> Self {
        Self {
            id: default_id(),
            role: Role::User,
            content: vec![ContentBlock::text(text)],
            timestamp: None,
        }
    }

    pub fn assistant(text: impl Into<String>) -> Self {
        Self {
            id: default_id(),
            role: Role::Assistant,
            content: vec![ContentBlock::text(text)],
            timestamp: None,
        }
    }

    pub fn system(text: impl Into<String>) -> Self {
        Self {
            id: default_id(),
            role: Role::System,
            content: vec![ContentBlock::text(text)],
            timestamp: None,
        }
    }

    pub fn text_content(&self) -> String {
        self.content
            .iter()
            .filter_map(|b| b.as_text())
            .collect::<Vec<_>>()
            .join("\n")
    }
}

/// Status of an ACP session or prompt execution.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SessionStatus {
    Idle,
    Running,
    Completed,
    Failed,
    Cancelled,
}

impl fmt::Display for SessionStatus {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SessionStatus::Idle => write!(f, "idle"),
            SessionStatus::Running => write!(f, "running"),
            SessionStatus::Completed => write!(f, "completed"),
            SessionStatus::Failed => write!(f, "failed"),
            SessionStatus::Cancelled => write!(f, "cancelled"),
        }
    }
}

/// Execution mode for a session (`plan` | `agent` | `code` | `chat`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SessionMode {
    /// Read-only architecture planning and specification (`/plan`, `/ask`).
    #[serde(alias = "ask")]
    Plan,
    /// Autonomous coding and tool execution (`/agent`).
    #[default]
    Agent,
    /// Direct surgical code synthesis (`/code`).
    Code,
    /// General projectless conversation (`/chat`).
    Chat,
}

impl SessionMode {
    pub const ALL: [SessionMode; 4] = [
        SessionMode::Plan,
        SessionMode::Agent,
        SessionMode::Code,
        SessionMode::Chat,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            SessionMode::Plan => "plan",
            SessionMode::Agent => "agent",
            SessionMode::Code => "code",
            SessionMode::Chat => "chat",
        }
    }

    pub const fn label(self) -> &'static str {
        match self {
            SessionMode::Plan => "Plan",
            SessionMode::Agent => "Agent",
            SessionMode::Code => "Code",
            SessionMode::Chat => "Chat",
        }
    }

    /// Cycle to the next project mode (`Plan -> Agent -> Code -> Plan`; `Chat` -> `Plan`).
    pub const fn next(self) -> Self {
        match self {
            SessionMode::Plan => SessionMode::Agent,
            SessionMode::Agent => SessionMode::Code,
            SessionMode::Code | SessionMode::Chat => SessionMode::Plan,
        }
    }

    /// Parse a case-insensitive mode name (accepting `ask` as an alias for `plan`).
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "plan" | "ask" => Some(Self::Plan),
            "agent" => Some(Self::Agent),
            "code" => Some(Self::Code),
            "chat" => Some(Self::Chat),
            _ => None,
        }
    }
}

impl fmt::Display for SessionMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

fn default_true() -> bool {
    true
}

/// Status of an item in a live structured todo checklist.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TodoStatus {
    Pending,
    InProgress,
    Completed,
    Cancelled,
}

/// One structured item in the runtime's session todo list.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TodoItem {
    pub id: String,
    #[serde(alias = "task")]
    pub content: String,
    pub status: TodoStatus,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parent: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none", alias = "updated_at")]
    pub updated_at: Option<String>,
}

/// Metadata and markdown preview for a generated plan document (`.hex/plans/*.md`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlanArtifact {
    pub path: String,
    pub title: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub markdown: Option<String>,
}

// ---------------------------------------------------------------------------
// ACP Protocol Requests and Responses
// ---------------------------------------------------------------------------

pub const HEX_CONTRACT_VERSION: u32 = 1;
pub const JSONRPC_CONFIG_REVISION_CONFLICT: i64 = -32001;
pub const JSONRPC_EXTENSION_REVISION_CONFLICT: i64 = -32002;
pub const HEX_FEATURE_SETTINGS_READ: &str = "settings.read";
pub const HEX_FEATURE_SETTINGS_WRITE: &str = "settings.write";
pub const HEX_FEATURE_PROVIDERS_LIST: &str = "providers.list";
pub const HEX_FEATURE_PROVIDER_CREDENTIALS_WRITE: &str = "providers.credentials.write";
pub const HEX_FEATURE_TOOLS_LIST: &str = "tools.list";
pub const HEX_FEATURE_SKILLS_LIST: &str = "skills.list";
pub const HEX_FEATURE_EXTENSIONS_LIST: &str = "extensions.list";
pub const HEX_FEATURE_EXTENSIONS_READ: &str = "extensions.read";
pub const HEX_FEATURE_EXTENSIONS_WRITE: &str = "extensions.write";
pub const HEX_FEATURE_EXTENSIONS_CREDENTIALS_WRITE: &str = "extensions.credentials.write";
pub const HEX_FEATURE_EXTENSIONS_HEALTH: &str = "extensions.health";
pub const HEX_FEATURE_EXTENSIONS_DISCOVERY: &str = "extensions.discovery";
pub const HEX_FEATURE_MCP_SERVERS_READ: &str = "mcp.servers.read";
pub const HEX_FEATURE_MCP_SERVERS_WRITE: &str = "mcp.servers.write";
pub const HEX_FEATURE_CLOUD_TASKS_READ: &str = "cloud.tasks.read";
pub const HEX_FEATURE_CLOUD_TASKS_WRITE: &str = "cloud.tasks.write";

/// Client info sent in `initialize`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClientInfo {
    pub name: String,
    pub version: String,
}

/// Client capabilities sent in `initialize`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClientCapabilities {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub streaming: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tools: Option<bool>,
}

/// Parameters for `initialize` method.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InitializeParams {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub protocol_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hex_contract_version: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub client_info: Option<ClientInfo>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub capabilities: Option<ClientCapabilities>,
}

/// Server info returned by `initialize`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ServerInfo {
    pub name: String,
    pub version: String,
}

/// Session capabilities returned by server.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SessionCapabilities {
    pub streaming: bool,
    pub cancel: bool,
    pub history: bool,
}

/// Tools capabilities returned by server.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolsCapabilities {
    pub list_changed: bool,
}

/// Capabilities descriptor in InitializeResponse.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ServerCapabilities {
    pub session: SessionCapabilities,
    pub tools: ToolsCapabilities,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompts: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub features: Vec<String>,
}

/// Result returned from `initialize` call.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InitializeResponse {
    pub protocol_version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub protocol_dialect: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hex_contract_version: Option<u32>,
    pub capabilities: ServerCapabilities,
    pub server_info: ServerInfo,
}

impl InitializeResponse {
    pub fn supports_settings_read(&self) -> bool {
        self.supports_feature(HEX_FEATURE_SETTINGS_READ)
    }

    pub fn supports_settings_write(&self) -> bool {
        self.supports_feature(HEX_FEATURE_SETTINGS_WRITE)
    }

    pub fn supports_providers_list(&self) -> bool {
        self.supports_feature(HEX_FEATURE_PROVIDERS_LIST)
    }

    pub fn supports_provider_credentials_write(&self) -> bool {
        self.supports_feature(HEX_FEATURE_PROVIDER_CREDENTIALS_WRITE)
    }

    pub fn supports_extensions_list(&self) -> bool {
        self.supports_feature(HEX_FEATURE_EXTENSIONS_LIST)
    }

    pub fn supports_extensions_read(&self) -> bool {
        self.supports_feature(HEX_FEATURE_EXTENSIONS_READ)
    }

    pub fn supports_extensions_write(&self) -> bool {
        self.supports_feature(HEX_FEATURE_EXTENSIONS_WRITE)
    }

    pub fn supports_extensions_credentials_write(&self) -> bool {
        self.supports_feature(HEX_FEATURE_EXTENSIONS_CREDENTIALS_WRITE)
    }

    pub fn supports_extensions_health(&self) -> bool {
        self.supports_feature(HEX_FEATURE_EXTENSIONS_HEALTH)
    }

    pub fn supports_extensions_discovery(&self) -> bool {
        self.supports_feature(HEX_FEATURE_EXTENSIONS_DISCOVERY)
    }

    pub fn supports_mcp_servers_read(&self) -> bool {
        self.supports_feature(HEX_FEATURE_MCP_SERVERS_READ)
    }

    pub fn supports_mcp_servers_write(&self) -> bool {
        self.supports_feature(HEX_FEATURE_MCP_SERVERS_WRITE)
    }

    pub fn supports_cloud_tasks_read(&self) -> bool {
        self.supports_feature(HEX_FEATURE_CLOUD_TASKS_READ)
    }

    pub fn supports_cloud_tasks_write(&self) -> bool {
        self.supports_feature(HEX_FEATURE_CLOUD_TASKS_WRITE)
    }

    pub fn supports_feature(&self, feature: &str) -> bool {
        self.capabilities
            .features
            .iter()
            .any(|item| item == feature)
    }
}

/// Parameters for `session/new`.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionNewParams {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cwd: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub root_uri: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
}

/// Result returned from `session/new`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionNewResponse {
    pub session_id: String,
    pub cwd: String,
    pub model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
    #[serde(default)]
    pub provider: Option<String>,
    #[serde(default)]
    pub tools_count: Option<usize>,
    #[serde(default)]
    pub skills_count: Option<usize>,
    #[serde(default)]
    pub cow_backend: Option<String>,
    #[serde(default)]
    pub splash_text: Option<String>,
}

/// Parameters for `session/load`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionLoadParams {
    pub session_id: String,
}

/// Result returned from `session/load`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionLoadResponse {
    pub session_id: String,
    pub cwd: String,
    pub model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
    pub history_count: usize,
    /// Prior turns (prompt/response pairs) so clients can replay the transcript.
    #[serde(default)]
    pub history: Vec<SessionHistoryTurn>,
}

/// One completed turn in a session transcript.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionHistoryTurn {
    // The server stores transcript turns with snake_case keys.
    #[serde(default, rename = "task_id")]
    pub task_id: Option<String>,
    #[serde(default)]
    pub prompt: String,
    #[serde(default)]
    pub response: String,
    #[serde(default)]
    pub status: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duration: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PagedHistoryTurn {
    #[serde(flatten)]
    pub turn: SessionHistoryTurn,
    pub turn_index: usize,
    pub prompt_chars: usize,
    pub response_chars: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HistoryPage {
    pub history: Vec<PagedHistoryTurn>,
    pub history_count: usize,
    #[serde(default)]
    pub next_before: Option<usize>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PagedSessionLoad {
    pub session_id: String,
    pub cwd: String,
    pub model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
    #[serde(flatten)]
    pub page: HistoryPage,
}

/// Parameters for `session/prompt`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionPromptParams {
    pub session_id: String,
    pub prompt: serde_json::Value,
    /// Operator-attached local file paths; the runtime reads each one with a
    /// size budget and appends it to the prompt. Empty means no attachments.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub attachments: Vec<String>,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        rename = "project_session_id"
    )]
    pub project_session_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
}

impl SessionPromptParams {
    pub fn new_text(session_id: impl Into<String>, prompt_text: impl Into<String>) -> Self {
        Self {
            session_id: session_id.into(),
            prompt: serde_json::Value::String(prompt_text.into()),
            attachments: Vec::new(),
            project_session_id: None,
            mode: None,
        }
    }

    pub fn new_text_with_attachments(
        session_id: impl Into<String>,
        prompt_text: impl Into<String>,
        attachments: Vec<String>,
    ) -> Self {
        Self {
            session_id: session_id.into(),
            prompt: serde_json::Value::String(prompt_text.into()),
            attachments,
            project_session_id: None,
            mode: None,
        }
    }

    pub fn with_mode(mut self, mode: SessionMode) -> Self {
        self.mode = Some(mode);
        self
    }
}

/// Result returned from `session/prompt`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionPromptResponse {
    pub session_id: String,
    pub status: String,
    pub content: Vec<ContentBlock>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub task_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub response_chars: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub turn_index: Option<usize>,
}

impl SessionPromptResponse {
    pub fn text_content(&self) -> String {
        self.content
            .iter()
            .filter_map(|c| c.as_text())
            .collect::<Vec<_>>()
            .join("\n")
    }

    pub fn is_completed(&self) -> bool {
        self.status == "completed" || self.status == "succeeded"
    }
}

/// Parameters for `session/cancel`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionCancelParams {
    pub session_id: String,
}

/// Result returned from `session/cancel`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionCancelResponse {
    pub session_id: String,
    pub cancelled: bool,
}

/// Summary item in `session/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionListItem {
    pub session_id: String,
    pub cwd: String,
    pub model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
    #[serde(skip_serializing_if = "Option::is_none", alias = "created_at")]
    pub created_at: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none", alias = "updated_at")]
    pub updated_at: Option<f64>,
    pub turns: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub archived: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub pinned: bool,
}

/// Result returned from `session/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SessionListResponse {
    pub sessions: Vec<SessionListItem>,
}

/// Result of `session/rename`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionRenameResponse {
    pub session_id: String,
    pub title: String,
}

/// Result of `session/delete`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionDeleteResponse {
    pub session_id: String,
    pub deleted: bool,
}

/// Result of `session/archive` / `session/pin` (value echoes the applied flag).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionFlagResponse {
    pub session_id: String,
    pub archived: bool,
    pub pinned: bool,
}

// -- Project registry (`project/list`, `project/add`, `project/switch`) ---

/// Registered project record returned by `ProjectRegistry` (`~/.hex/projects.json`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct ProjectRecord {
    pub id: String,
    pub name: String,
    pub path: String,
    pub stack: String,
    pub last_active: String,
    pub task_count: u64,
    pub config_path: String,
}

impl Default for ProjectRecord {
    fn default() -> Self {
        Self {
            id: String::new(),
            name: String::new(),
            path: String::new(),
            stack: "generic".to_string(),
            last_active: String::new(),
            task_count: 0,
            config_path: String::new(),
        }
    }
}

/// Result returned from `project/list`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct ProjectListResponse {
    pub projects: Vec<ProjectRecord>,
    pub active_workspace: String,
    pub initialized: bool,
}

/// Result returned from `project/add` and `project/switch`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProjectMutationResponse {
    pub project: ProjectRecord,
    pub active_workspace: String,
    #[serde(default)]
    pub initialized: bool,
}

/// Result returned from `project/remove`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct ProjectRemoveResponse {
    pub removed: bool,
    pub projects: Vec<ProjectRecord>,
    pub active_workspace: String,
}

// -- Settings surface (`config/get`, `config/set`) -------------------------
// The Python side validates against a whitelist (CONFIG_SCHEMA) and only ever
// echoes whitelisted keys back, so these typed structs can safely skip absent
// fields ("not set" on the desktop) without ever carrying secrets.

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct ModelSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cloud_provider: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cloud_model_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub profile: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub compressor_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cloud_base_url: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct RuntimeSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_turns: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct WebSearchSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct CloudSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub base_url: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct LearningSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub auto_reflect: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct RetentionSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub workspace_ttl: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cas_ttl: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub auto_vacuum: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct NotificationSettings {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub approvals: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub alerts: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct SettingsConfig {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<ModelSettings>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub runtime: Option<RuntimeSettings>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub web_search: Option<WebSearchSettings>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cloud: Option<CloudSettings>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub learning: Option<LearningSettings>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub retention: Option<RetentionSettings>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notifications: Option<NotificationSettings>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConfigSettingKind {
    Text,
    Choice,
    Int,
    Bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigSettingSpec {
    pub kind: ConfigSettingKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub required: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max: Option<u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub options: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_length: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigSettingsSchema {
    pub version: u32,
    pub fields: std::collections::BTreeMap<String, ConfigSettingSpec>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderCredentialSource {
    CredentialsFile,
    Environment,
    None,
    NotSupported,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderCredentialStorage {
    pub path: String,
    pub scope: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderEndpointSource {
    ProviderEnvironment,
    CredentialsFile,
    ModelConfig,
    Default,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderDescriptor {
    pub id: String,
    pub name: String,
    pub category: String,
    pub requires_api_key: bool,
    pub credential_env_var: Option<String>,
    pub credential_configured: bool,
    pub credential_source: ProviderCredentialSource,
    pub credential_writable: bool,
    pub base_url_env_var: Option<String>,
    pub default_base_url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub effective_base_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub endpoint_source: Option<ProviderEndpointSource>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub endpoint_env_var: Option<String>,
    #[serde(default)]
    pub endpoint_writable: bool,
    pub signup_url: Option<String>,
    pub description: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProvidersListResponse {
    pub storage: ProviderCredentialStorage,
    pub providers: Vec<ProviderDescriptor>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderEndpointMutationResponse {
    pub provider: ProviderDescriptor,
    pub changed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderCredentialMutationResponse {
    pub provider: ProviderDescriptor,
    pub changed: bool,
}

/// Result of `config/get` / `config/set`. `options` maps dotted keys to the
/// backend's allowed choice vocabularies (single source of truth for pickers).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigGetResponse {
    pub path: String,
    pub workspace: String,
    pub data_dir: String,
    pub config: SettingsConfig,
    pub options: serde_json::Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub schema: Option<ConfigSettingsSchema>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub revision: Option<String>,
}

/// Result of `config/set`; `changed` lists the dotted keys written.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigSetResponse {
    pub path: String,
    pub workspace: String,
    pub data_dir: String,
    pub config: SettingsConfig,
    pub options: serde_json::Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub schema: Option<ConfigSettingsSchema>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub revision: Option<String>,
    pub changed: Vec<String>,
}

// -- Cloud account (`cloud/auth/*`, `cloud/devices/*`) --------------------
// The Python ACP server returns these raw snake_case dicts from
// cloud/session.py; field names mirror hex-backend's device rows.

/// Local cloud account/device session state (`cloud/auth/status`, `cloud/auth/login`, `cloud/auth/logout`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CloudAuthStatus {
    pub base_url: String,
    pub logged_in: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub email: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub device_record_id: Option<String>,
    #[serde(default)]
    pub device_enrolled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
}

/// One enrolled device row as stored by hex-backend (`cloud/devices/list`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CloudDevice {
    pub device_record_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub encrypted_device_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub device_pubkey: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trust_state: Option<String>,
    #[serde(default)]
    pub host_eligible: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_seen_at: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub revoked_at: Option<i64>,
}

/// Result returned from `cloud/devices/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CloudDevicesList {
    pub devices: Vec<CloudDevice>,
}

/// Result returned from `cloud/devices/revoke`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CloudRevokeResult {
    pub revoked: bool,
    pub device_record_id: String,
}

/// Authenticated team peer link reported by `team/status`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamPeerStatus {
    pub device_record_id: String,
    #[serde(default)]
    pub role: Option<String>,
    #[serde(default)]
    pub host_eligible: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub transport: Option<String>,
    #[serde(default)]
    pub closed: bool,
    #[serde(default)]
    pub pending_turns: u64,
    #[serde(default)]
    pub pending_scopes: u64,
    #[serde(default)]
    pub pending_activities: u64,
    #[serde(default)]
    pub activity_queue: u64,
    #[serde(default)]
    pub pending_queries: u64,
    #[serde(default)]
    pub pending_approvals: u64,
    #[serde(default)]
    pub receiving_turn: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub remote_role: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_error: Option<String>,
    /// Enrolled peer signing key, published so the desktop can address the
    /// E2EE provider-key vault at this peer.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub signing_public_key: Option<String>,
}

/// One signed, epoch-fenced Teams fast-lane event.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamActivityEvent {
    pub version: u32,
    pub event_id: String,
    pub kind: String,
    pub project_session_id: String,
    pub host_epoch: u64,
    pub author_device_record_id: String,
    pub created_at: u64,
    pub summary: String,
    pub paths: Vec<String>,
    pub symbols: Vec<String>,
    pub data: serde_json::Value,
}

/// An active soft scope claim with its deterministic expiry and conflict state.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamScopeLock {
    #[serde(flatten)]
    pub event: TeamActivityEvent,
    pub expires_at: u64,
    pub conflicts: bool,
}

/// Local durable blackboard journal accounting.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamActivityStoreStatus {
    pub events: u64,
    pub journal_events: u64,
    pub bytes: u64,
    pub event_limit: u64,
    pub bytes_limit: u64,
    pub corrupt: bool,
    pub path: String,
}

/// Session-scoped fast-lane snapshot returned by `team/activity/status`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamActivityStatus {
    pub store: TeamActivityStoreStatus,
    pub scope_locks: Vec<TeamScopeLock>,
    pub peer_state: Vec<TeamActivityEvent>,
    pub blackboard: Vec<TeamActivityEvent>,
    pub recent: Vec<TeamActivityEvent>,
}

/// Result of publishing a signed scope, blackboard, or contract event.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamActivityMutation {
    pub accepted: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub queued: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub peer_count: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duplicate: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub event: Option<TeamActivityEvent>,
}

/// Parameters for claiming or renewing a soft scope.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamScopeClaimParams {
    pub task_id: String,
    #[serde(default)]
    pub paths: Vec<String>,
    #[serde(default)]
    pub symbols: Vec<String>,
    pub ttl_seconds: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub claim_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub summary: Option<String>,
}

/// Parameters for releasing an owned soft scope.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamScopeReleaseParams {
    pub task_id: String,
    pub claim_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub paths: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub symbols: Option<Vec<String>>,
}

/// Parameters for extending an active claim without changing its identity.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamScopeRenewParams {
    pub task_id: String,
    pub claim_id: String,
    pub ttl_seconds: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub summary: Option<String>,
}

/// Parameters for publishing a shared architectural note.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamBlackboardNoteParams {
    pub body: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub task_id: Option<String>,
    #[serde(default)]
    pub pinned: bool,
}

/// Parameters for publishing a public interface contract change.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamContractChangeParams {
    pub task_id: String,
    pub path: String,
    pub symbol: String,
    pub before: String,
    pub after: String,
}

/// Parameters for a bounded one-hop peer question.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamPeerQueryParams {
    pub device_record_id: String,
    pub question: String,
    pub task_id: String,
}

/// Cached answer returned by `team/peer/query`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamPeerQueryResult {
    pub accepted: bool,
    pub request_id: String,
    pub device_record_id: String,
    pub answer: String,
    pub cached: bool,
    pub shared: bool,
}

/// Parameters for offering a task to the shared team queue.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamTaskOfferParams {
    pub task_id: String,
    pub goal: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub paths: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub symbols: Option<Vec<String>>,
}

/// Parameters for claiming from the shared team queue; omit `task_id` to
/// claim the first open offer that does not overlap the given paths.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamTaskClaimParams {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub task_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub paths: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub symbols: Option<Vec<String>>,
}

/// Result of claiming a shared task-queue offer.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamTaskClaimResult {
    pub task_id: String,
    pub claim_id: String,
    pub state: String,
    #[serde(default)]
    pub claimed_by: String,
    #[serde(default)]
    pub offered_by: String,
}

/// Payload of one open task-queue offer event.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamTaskOfferData {
    pub task_id: String,
    pub goal: String,
    pub state: String,
    #[serde(default)]
    pub claim_id: String,
}

/// One signed task-queue offer from `team/task/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamTaskOffer {
    pub event_id: String,
    pub author_device_record_id: String,
    pub created_at: u64,
    #[serde(default)]
    pub paths: Vec<String>,
    #[serde(default)]
    pub symbols: Vec<String>,
    pub data: TeamTaskOfferData,
}

/// Open task-queue offers returned by `team/task/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamTaskList {
    #[serde(default)]
    pub offers: Vec<TeamTaskOffer>,
}

/// Result of checking the workspace for `jj` conflicts needing reconciliation.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamConflictReport {
    pub checked: bool,
    #[serde(default)]
    pub conflicts: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(default)]
    pub reported: Vec<TeamConflictReported>,
}

/// One reported `jj` conflict change and its conflicted paths.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamConflictReported {
    pub change_id: String,
    #[serde(default)]
    pub files: Vec<String>,
}

/// Per-session replication health from `team/replication/doctor`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamReplicationSessionHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_applied_seq: Option<u64>,
    #[serde(default)]
    pub turn_records: usize,
    #[serde(default)]
    pub pending: bool,
    #[serde(default)]
    pub base_snapshot_present: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub base_tree_sha_matches: Option<bool>,
}

/// One detected replication problem.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamReplicationProblem {
    pub session: String,
    pub issue: String,
}

/// Integrity and disk-usage report from `team/replication/doctor`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamReplicationDoctor {
    #[serde(default)]
    pub version: u64,
    #[serde(default)]
    pub sessions: std::collections::BTreeMap<String, TeamReplicationSessionHealth>,
    #[serde(default)]
    pub problems: Vec<TeamReplicationProblem>,
    #[serde(default)]
    pub orphaned_heads: usize,
    #[serde(default)]
    pub orphaned_staging: usize,
    #[serde(default)]
    pub bytes_on_disk: u64,
    #[serde(default)]
    pub root: String,
}

/// Counts removed by `team/replication/prune`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamReplicationPruneResult {
    #[serde(default)]
    pub removed_turn_records: u64,
    #[serde(default)]
    pub removed_head_snapshots: u64,
    #[serde(default)]
    pub removed_staging_entries: u64,
}

/// Parameters for pruning replicated team history.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamReplicationPruneParams {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_turns: Option<u64>,
}

/// Provider ids stored in the local OS-keychain key vault (never key material).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VaultStatus {
    #[serde(default)]
    pub providers: Vec<String>,
    #[serde(default)]
    pub keychain_available: bool,
}

/// Parameters for an E2EE provider-key transfer with one enrolled peer.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VaultTransferParams {
    pub peer_device_id: String,
    pub peer_signing_public_key: String,
    #[serde(default)]
    pub providers: Vec<String>,
}

/// Result of a device-to-device provider-key transfer.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VaultTransferResult {
    #[serde(default)]
    pub pushed: Vec<String>,
    #[serde(default)]
    pub imported: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from_device: Option<String>,
    #[serde(default)]
    pub peer_device_record_id: String,
}

/// Result of activating one vaulted provider key locally.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VaultActivateResult {
    #[serde(default)]
    pub provider: serde_json::Value,
    #[serde(default)]
    pub activated: bool,
}

/// Safe remote approval metadata; raw tool arguments never cross the Team wire.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamApprovalRequest {
    pub request_id: String,
    pub project_session_id: String,
    pub host_epoch: u64,
    pub task_id: String,
    pub tool_name: String,
    pub risk_class: String,
    pub args_sha256: String,
    pub summary: String,
    pub created_at: u64,
    pub expires_at: u64,
    pub author_device_record_id: String,
}

/// Pending incoming and outgoing approvals for one runtime.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamApprovalStatus {
    #[serde(default)]
    pub incoming: Vec<TeamApprovalRequest>,
    #[serde(default)]
    pub outgoing: Vec<TeamApprovalRequest>,
    pub local_device_id: String,
    pub local_role: String,
}

/// Parameters for a verified manual Coordinator lease handoff.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamHandoffParams {
    pub project_session_id: String,
    pub target_device_id: String,
}

/// Parameters for a signed, one-time remote approval decision.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamApprovalRespondParams {
    pub project_session_id: String,
    pub request_id: String,
    pub decision: String,
}

/// Result of delivering a signed Team approval decision.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamApprovalResponse {
    pub accepted: bool,
    pub request_id: String,
    pub decision: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duplicate: Option<bool>,
}

/// Session-scoped team runtime status returned by `team/status` and `team/start`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamRuntimeStatus {
    #[serde(default)]
    pub running: bool,
    pub team_id: String,
    pub project_session_id: String,
    pub local_device_id: String,
    pub mode: String,
    pub host_epoch: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub primary_device_record_id: Option<String>,
    pub committed_turn_seq: u64,
    pub applied_turn_seq: u64,
    #[serde(default)]
    pub pending_turns: u64,
    #[serde(default)]
    pub peers: Vec<TeamPeerStatus>,
    #[serde(default)]
    pub connecting: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_error: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub activity: Option<TeamActivityStatus>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub local_role: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approvals: Option<TeamApprovalStatus>,
}

/// Teams notification forwarded through the existing `cloud/event` channel.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TeamEvent {
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub team_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub project_session_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host_epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn_seq: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub device_record_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub author_device_record_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_type: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub activity_kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub event_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub relayed: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duplicate: Option<bool>,
}

/// Push notification emitted by the ACP server as `cloud/event`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CloudEvent {
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub email: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub device_record_id: Option<String>,
}

/// One available component update from the signed hex-backend release check.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudUpdateItem {
    pub component: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub installed_version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mandatory: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub release_notes: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rollback_to: Option<String>,
}

/// Verified verdict payload from `cloud/update/check`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudUpdatePlan {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub apply_allowed: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mandatory_upgrade_required: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub channel: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub updates: Option<Vec<CloudUpdateItem>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rollbacks: Option<Vec<serde_json::Value>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub compatibility_issues: Option<Vec<serde_json::Value>>,
}

/// Verified remote-config bundle from `cloud/config/evaluate`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudFlags {
    #[serde(default)]
    pub flags: std::collections::BTreeMap<String, bool>,
    #[serde(default)]
    pub kill_switches: std::collections::BTreeMap<String, serde_json::Value>,
}

/// Request parameters for `cloud/update/check`.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudUpdateCheckParams {
    /// Installed component versions, e.g. `{"hex-desktop": "0.1.0"}`.
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub installed_versions: std::collections::BTreeMap<String, String>,
    /// Release channel: `stable`, `beta`, or `nightly`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub channel: Option<String>,
    /// Platform identifier, e.g. `darwin-arm64`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
}

/// Opt-in telemetry availability from `cloud/telemetry/status`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudTelemetryStatus {
    pub enabled: bool,
    pub base_url: String,
}

/// One operational telemetry event sent through `cloud/telemetry/record`.
///
/// Metrics must stay inside the backend allowlist (`latency_ms`, `duration_ms`,
/// `count`, `attempt`, `exit_code`, `success`, `provider`, `error_code`) and
/// must never contain prompts, responses, code, or paths.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudTelemetryEvent {
    pub kind: String,
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub metrics: std::collections::BTreeMap<String, serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub component: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub os: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
}

/// Receipt returned by `cloud/telemetry/record`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct CloudTelemetryReceipt {
    pub accepted: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// One model in the live backend catalog (`session/models`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CatalogModel {
    pub id: String,
    pub display_name: String,
    pub provider: String,
    pub is_local: bool,
}

/// Result returned from `session/models`: live discovery, never a hardcoded list.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelCatalog {
    pub session_id: String,
    pub active_model: String,
    pub provider: String,
    pub models: Vec<CatalogModel>,
    /// Partial discovery failure: some providers could not be queried.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Tool definition in `tools/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolDefinition {
    pub name: String,
    pub description: String,
    #[serde(default)]
    pub parameters: serde_json::Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub risk_class: Option<String>,
}

/// Result returned from `tools/list`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolsListResponse {
    pub tools: Vec<ToolDefinition>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ToolPolicyMode {
    Default,
    Allow,
    Ask,
    Deny,
}

/// Live tool definition with its effective approval policy.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolPolicyEntry {
    #[serde(flatten)]
    pub definition: ToolDefinition,
    pub policy_mode: ToolPolicyMode,
    pub policy_default: bool,
    pub policy_writable: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolsPolicyResponse {
    pub tools: Vec<ToolPolicyEntry>,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolPolicyMutationResponse {
    pub tools: Vec<ToolPolicyEntry>,
    pub revision: String,
    pub changed: Vec<String>,
}

/// Read-only summary of an installed extension.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSummary {
    pub id: String,
    pub name: String,
    pub description: String,
    pub version: String,
    pub category: String,
    pub author: String,
    pub homepage: String,
    pub license: String,
    pub permissions: Vec<String>,
    pub enabled: bool,
    pub status: String,
    pub source_kind: String,
    pub source_ref: String,
    pub manifest_sha256: String,
    pub skill_count: usize,
    pub server_count: usize,
    pub secret_count: usize,
    pub installed_at: String,
    pub updated_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_slug: Option<String>,
    #[serde(default)]
    pub verified: bool,
}

/// Installed extension detail. Manifests never contain resolved credentials.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionDetail {
    #[serde(flatten)]
    pub summary: ExtensionSummary,
    pub manifest: serde_json::Value,
    pub skills: Vec<ExtensionSkill>,
    pub servers: Vec<ExtensionServer>,
    pub secrets: Vec<ExtensionSecretMetadata>,
    pub health: ExtensionHealth,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSkill {
    pub id: String,
    pub name: String,
    pub description: String,
    pub status: String,
    pub risk_class: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bundle_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scan: Option<serde_json::Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionServer {
    pub name: String,
    pub transport: String,
    pub registered: bool,
}

/// Metadata only; the ACP contract has no field for a stored secret value.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ExtensionSecretMetadata {
    pub key: String,
    pub label: String,
    pub required: bool,
    pub description: String,
    pub configured: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionServerHealth {
    pub name: String,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionHealth {
    pub status: String,
    pub servers: Vec<ExtensionServerHealth>,
    pub missing_secrets: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionTheme {
    pub extension_id: String,
    pub id: String,
    pub name: String,
    pub description: String,
    pub colors: std::collections::BTreeMap<String, String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum ExtensionCardFieldType {
    Text,
    Number,
    Boolean,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCardField {
    pub label: String,
    pub path: String,
    #[serde(rename = "type")]
    pub field_type: ExtensionCardFieldType,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionStructuredCard {
    pub extension_id: String,
    pub tool_name: String,
    pub title: String,
    pub fields: Vec<ExtensionCardField>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionPresentation {
    #[serde(default)]
    pub themes: Vec<ExtensionTheme>,
    #[serde(default)]
    pub structured_cards: Vec<ExtensionStructuredCard>,
}

impl ExtensionPresentation {
    pub fn card_for_tool(&self, tool_name: &str) -> Option<&ExtensionStructuredCard> {
        self.structured_cards.iter().find(|card| {
            card.tool_name == tool_name
                && card
                    .tool_name
                    .starts_with(&format!("ext:{}:", card.extension_id))
        })
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionsListResponse {
    pub extensions: Vec<ExtensionSummary>,
    #[serde(default)]
    pub presentation: ExtensionPresentation,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionDetailResponse {
    pub extension: ExtensionDetail,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionMutationResponse {
    pub extension: ExtensionSummary,
    pub revision: String,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionIdParams {
    pub extension_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_revision: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSetEnabledParams {
    pub extension_id: String,
    pub enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approve: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_revision: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionInstallParams {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<ExtensionSource>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enable: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_revision: Option<String>,
}

/// Public, secret-free source selector accepted by the runtime.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSource {
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none", rename = "ref")]
    pub git_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub registry_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub server_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MarketplaceEntry {
    pub id: String,
    pub name: String,
    pub description: String,
    pub version: String,
    pub author: String,
    pub homepage: String,
    pub category: String,
    pub permissions: Vec<String>,
    pub source: ExtensionSource,
    pub installable: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unavailable_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_slug: Option<String>,
    #[serde(default)]
    pub verified: bool,
    #[serde(default)]
    pub featured: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub section: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MarketplaceSource {
    pub id: String,
    pub name: String,
    pub kind: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSearchParams {
    #[serde(default)]
    pub query: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cursor: Option<String>,
    #[serde(default = "default_extension_search_limit")]
    pub limit: u32,
}

fn default_extension_search_limit() -> u32 {
    30
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSearchResponse {
    pub entries: Vec<MarketplaceEntry>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub next_cursor: Option<String>,
    pub sources: Vec<MarketplaceSource>,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSourcesResponse {
    pub sources: Vec<MarketplaceSource>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSourceAddParams {
    pub id: String,
    pub name: String,
    pub url: String,
    #[serde(default, skip_serializing_if = "Option::is_none", rename = "ref")]
    pub git_ref: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionSourceIdParams {
    pub id: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionUpdateItem {
    pub id: String,
    pub current_version: String,
    pub latest_version: String,
    pub current_sha256: String,
    pub latest_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionUpdatesResponse {
    pub updates: Vec<ExtensionUpdateItem>,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionLockEntry {
    pub version: String,
    pub source_kind: String,
    pub source_ref: String,
    pub manifest_sha256: String,
    pub enabled: bool,
    pub source: ExtensionSource,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionLockDocument {
    pub version: u32,
    pub revision: String,
    pub extensions: std::collections::BTreeMap<String, ExtensionLockEntry>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionLockWriteResult {
    pub path: String,
    pub revision: String,
    pub extension_count: usize,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionLockSyncResult {
    pub installed: Vec<String>,
    pub skipped: Vec<String>,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionUninstallResponse {
    pub id: String,
    pub uninstalled: bool,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionHealthResponse {
    pub extension_id: String,
    pub status: String,
    pub servers: Vec<ExtensionServerHealth>,
    pub missing_secrets: Vec<String>,
    pub revision: String,
}

/// Write-only credential input. It deliberately does not implement `Debug`.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCredentialSetParams {
    pub extension_id: String,
    pub key: String,
    pub credential: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCredentialDeleteParams {
    pub extension_id: String,
    pub key: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCredentialSetResponse {
    pub extension_id: String,
    pub key: String,
    pub configured: bool,
    pub revision: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCredentialDeleteResponse {
    pub extension_id: String,
    pub key: String,
    pub configured: bool,
    pub changed: bool,
    pub revision: String,
}

/// One `mcp_servers` entry from config.yaml, merged across global and project scope.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct McpServerSummary {
    pub id: String,
    /// `stdio` (command) or `http` (url).
    pub transport: String,
    #[serde(default)]
    pub command: Vec<String>,
    #[serde(default)]
    pub url: String,
    /// Plaintext environment/header values as stored in config.yaml.
    #[serde(default)]
    pub env: std::collections::BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cwd: Option<String>,
    /// `global`, `project`, or `both` when both config files define the id.
    pub scope: String,
    /// True when the running runtime process currently exposes this server's tools.
    pub registered: bool,
    pub tool_count: usize,
    #[serde(default)]
    pub tools: Vec<String>,
    /// Registration failure from this process, if the server could not start.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct McpServersResponse {
    pub servers: Vec<McpServerSummary>,
    /// Global `~/.hex/config.yaml` revision used for display and conflict feedback.
    pub revision: String,
    pub config_path: String,
    pub project_config_path: String,
    pub workspace: String,
}

/// Upsert one stdio or HTTP server into the chosen config.yaml scope.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct McpServerSaveParams {
    pub id: String,
    /// `global` or `project`.
    pub scope: String,
    /// `stdio` or `http`.
    pub transport: String,
    #[serde(default)]
    pub command: Vec<String>,
    #[serde(default)]
    pub url: String,
    #[serde(default)]
    pub env: std::collections::BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cwd: Option<String>,
    /// Previous id when renaming an existing server.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub previous_id: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct McpServerRemoveParams {
    pub id: String,
}

/// One cloud task queue record visible to the signed-in account.
///
/// Payload and result bodies never cross this boundary: only opaque encrypted
/// object-store references (`r2://` or `s3://`) are exposed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudTaskSummary {
    pub task_id: String,
    pub status: String,
    pub priority: String,
    #[serde(default)]
    pub attempts: u32,
    #[serde(default)]
    pub tokens_used: u64,
    pub created_at: u64,
    pub updated_at: u64,
    #[serde(default)]
    pub cancel_requested: bool,
    #[serde(default)]
    pub encrypted_payload_ref: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub encrypted_result_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
    #[serde(default)]
    pub max_wall_seconds: u32,
    #[serde(default)]
    pub max_tokens: u32,
    #[serde(default)]
    pub allow_network: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudTasksResponse {
    pub tasks: Vec<CloudTaskSummary>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudTaskResponse {
    pub task: CloudTaskSummary,
}

/// Submit one bounded cloud task by encrypted payload reference.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudTaskSubmitParams {
    pub encrypted_payload_ref: String,
    #[serde(default = "default_cloud_task_priority")]
    pub priority: String,
    #[serde(default = "default_cloud_task_wall_seconds")]
    pub max_wall_seconds: u32,
    #[serde(default = "default_cloud_task_tokens")]
    pub max_tokens: u32,
    #[serde(default = "default_cloud_task_retries")]
    pub max_retries: u32,
    #[serde(default = "default_cloud_task_result_ttl")]
    pub result_ttl_seconds: u32,
    #[serde(default = "default_cloud_task_cpu_seconds")]
    pub max_cpu_seconds: u32,
    #[serde(default = "default_cloud_task_memory_mb")]
    pub max_memory_mb: u32,
    #[serde(default = "default_cloud_task_disk_mb")]
    pub max_disk_mb: u32,
    #[serde(default)]
    pub allow_network: bool,
}

impl CloudTaskSubmitParams {
    pub fn new(encrypted_payload_ref: impl Into<String>) -> Self {
        Self {
            encrypted_payload_ref: encrypted_payload_ref.into(),
            priority: default_cloud_task_priority(),
            max_wall_seconds: default_cloud_task_wall_seconds(),
            max_tokens: default_cloud_task_tokens(),
            max_retries: default_cloud_task_retries(),
            result_ttl_seconds: default_cloud_task_result_ttl(),
            max_cpu_seconds: default_cloud_task_cpu_seconds(),
            max_memory_mb: default_cloud_task_memory_mb(),
            max_disk_mb: default_cloud_task_disk_mb(),
            allow_network: false,
        }
    }
}

fn default_cloud_task_priority() -> String {
    "standard".to_string()
}

fn default_cloud_task_wall_seconds() -> u32 {
    900
}

fn default_cloud_task_tokens() -> u32 {
    200_000
}

fn default_cloud_task_retries() -> u32 {
    2
}

fn default_cloud_task_result_ttl() -> u32 {
    86_400
}

fn default_cloud_task_cpu_seconds() -> u32 {
    3600
}

fn default_cloud_task_memory_mb() -> u32 {
    4096
}

fn default_cloud_task_disk_mb() -> u32 {
    4096
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CloudTaskCancelParams {
    pub task_id: String,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillsListParams {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub extension_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub status: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillListEntry {
    pub id: String,
    pub name: String,
    pub description: String,
    pub status: String,
    pub risk_class: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bundle_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub extension_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub category: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub icon_slug: Option<String>,
    #[serde(default)]
    pub verified: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillsListResponse {
    pub skills: Vec<SkillListEntry>,
    pub revision: String,
}

/// Read-only retention preview or completed sweep report returned by `maintenance/gcPreview` and `maintenance/gcRun`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct GcPreviewResponse {
    pub dry_run: bool,
    pub total_bytes_reclaimed: u64,
    #[serde(default)]
    pub total_reclaimed_human: String,
    pub workspaces_deleted: u64,
    pub workspaces_bytes: u64,
    pub snapshots_deleted: u64,
    pub snapshots_bytes: u64,
    pub cas_blobs_deleted: u64,
    pub cas_bytes: u64,
    #[serde(default)]
    pub vacuum_mode: String,
    pub duration_ms: u64,
    #[serde(default)]
    pub errors: Vec<String>,
}

/// Discovered derived build or cache directory inside a project workspace.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct BuildCacheEntry {
    pub id: String,
    pub label: String,
    pub kind: String,
    pub path: String,
    pub bytes: u64,
    pub size_human: String,
    pub git_tracked_files: u64,
    pub safe_to_clean: bool,
    pub active_processes: Vec<String>,
}

/// Storage & build-cache disk usage breakdown returned by `maintenance/storageBreakdown`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct StorageBreakdownResponse {
    pub data_dir: String,
    pub workspace_root: String,
    pub ledger_db_bytes: u64,
    pub workspaces_bytes: u64,
    pub snapshots_bytes: u64,
    pub cas_bytes: u64,
    pub sessions_bytes: u64,
    pub total_hex_bytes: u64,
    pub total_hex_human: String,
    pub disk_free_bytes: u64,
    pub disk_free_human: String,
    pub disk_total_bytes: u64,
    pub build_caches: Vec<BuildCacheEntry>,
    pub total_build_cache_bytes: u64,
    pub total_build_cache_human: String,
    pub duration_ms: u64,
}

/// Parameters for `maintenance/cleanArtifacts`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct CleanArtifactsParams {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub workspace_root: Option<String>,
    #[serde(default)]
    pub targets: Vec<String>,
    pub dry_run: bool,
    pub confirm: bool,
    #[serde(default)]
    pub force: bool,
}

/// Response returned by `maintenance/cleanArtifacts`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(rename_all = "camelCase", default)]
pub struct CleanArtifactsResponse {
    pub dry_run: bool,
    pub targets_cleaned: Vec<String>,
    pub files_removed: u64,
    pub logical_bytes_reclaimed: u64,
    pub logical_reclaimed_human: String,
    pub physical_bytes_reclaimed: u64,
    pub physical_reclaimed_human: String,
    pub disk_free_after_bytes: u64,
    pub disk_free_after_human: String,
    pub warnings: Vec<String>,
    pub errors: Vec<String>,
    pub duration_ms: u64,
}

/// Parameters for `tools/call`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ToolCallParams {
    pub name: String,
    #[serde(default)]
    pub arguments: serde_json::Value,
}

/// Result returned from `tools/call`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolCallResponse {
    pub content: Vec<ContentBlock>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub is_error: Option<bool>,
}

impl ToolCallResponse {
    pub fn output_text(&self) -> String {
        self.content
            .iter()
            .filter_map(|c| c.as_text())
            .collect::<Vec<_>>()
            .join("\n")
    }
}

/// Streaming notification payloads (`session/update`).
///
/// Canonical wire contract emitted by the Python ACP server
/// (`harness_core.client.acp`), shared by all HEX Rust clients:
/// - `updateType=agent_response` with `delta`: streaming assistant text.
/// - `updateType=agent_thought` with `delta`: streaming `<think>` reasoning;
///   only emitted when the model actually produced think-tag content.
/// - `updateType=tool` with nested `tool` ([`ToolUpdate`]): tool lifecycle.
/// - `updateType=mode` with `mode`: updated session execution mode.
/// - `updateType=todo` with `todos`: live checklist snapshot.
/// - `updateType=plan` with `plan`: generated `.hex/plans/*.md` artifact.
/// - `updateType=stream_end` with `status=Ready`: token stream finished.
/// - `updateType=status` with `status=Ready` (and `delta` when nothing
///   streamed): authoritative end of the prompt turn.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionUpdateNotification {
    pub session_id: String,
    pub update_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub delta: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub usage: Option<SessionUsage>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub todos: Option<Vec<TodoItem>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub plan: Option<PlanArtifact>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
}

/// Token usage of the completed turn, attached by the Python runtime to the
/// terminal `session/update` status. All fields come from the router's last
/// routed call — the UI never fabricates numbers when this is absent.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionUsage {
    pub input_tokens: u64,
    pub output_tokens: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub context_limit: Option<u64>,
}

impl SessionUpdateNotification {
    /// True when this notification terminates the active prompt turn.
    pub fn is_turn_terminal(&self) -> bool {
        if self.update_type == "stream_end" {
            return true;
        }
        if self.update_type == "status" {
            if let Some(status) = self.status.as_deref() {
                return status.eq_ignore_ascii_case("ready")
                    || status.eq_ignore_ascii_case("completed")
                    || status.eq_ignore_ascii_case("cancelled")
                    || status.eq_ignore_ascii_case("failed");
            }
        }
        false
    }
}

/// Nested tool lifecycle payload inside `session/update` (`updateType=tool`).
///
/// `event_type` is `start`, `complete`, or `error`; `call_id` correlates the
/// start event with its completion, and `payload` is a truncated JSON/text
/// rendering of the tool arguments (start) or result (complete/error). File
/// edit tools attach a bounded unified diff to their completion event.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolUpdate {
    pub event_type: String,
    pub tool_id: String,
    pub call_id: String,
    #[serde(default)]
    pub duration_ms: u64,
    #[serde(default)]
    pub payload: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diff: Option<String>,
}

/// Parameters for `session/approvalRequest` notification sent from server to client.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalRequestNotification {
    pub session_id: String,
    pub approval_id: String,
    pub tool_name: String,
    #[serde(default)]
    pub risk_level: String,
    #[serde(default)]
    pub parameters: String,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub blast_radius: String,
    #[serde(default)]
    pub cwd: String,
}

/// Parameters for `session/approvalDecision` method request sent from client to server.
///
/// `approve_scope` grants only matching calls within the backend's task/session lease.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalDecisionParams {
    pub approval_id: String,
    pub decision: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub lease_ttl_seconds: Option<u64>,
}

/// Response returned from `session/approvalDecision`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalDecisionResponse {
    pub approval_id: String,
    pub status: String,
    pub decision: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub applied: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub outcome: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lease_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lease_ttl_seconds: Option<u64>,
}

/// Interactive clarification prompt sent from server (`session/clarifyRequest`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ClarifyRequestNotification {
    pub session_id: String,
    pub clarify_id: String,
    pub question: String,
    #[serde(default)]
    pub options: Vec<String>,
    #[serde(default)]
    pub context: String,
    #[serde(default = "default_true")]
    pub allow_freeform: bool,
}

/// Parameters for `session/clarifyResponse` sent from client to server.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ClarifyResponseParams {
    pub clarify_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    pub answer: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub selected_option: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub skipped: bool,
}

/// Response returned from `session/clarifyResponse`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ClarifyResponseResult {
    pub clarify_id: String,
    pub status: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub applied: Option<bool>,
}

/// Parameters for `session/command` method request sent from client to server.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionCommandParams {
    pub session_id: String,
    pub command: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub args: Option<String>,
}

/// Response returned from `session/command`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionCommandResponse {
    pub session_id: String,
    pub command: String,
    pub output: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub is_error: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<SessionMode>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolResultPageParams {
    pub session_id: String,
    pub task_id: String,
    pub call_id: String,
    pub offset: usize,
    pub limit: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolResultPage {
    pub content: String,
    pub next_offset: Option<usize>,
    pub total_chars: usize,
}

/// Parameters for `session/subagents`, the cockpit's agents drill-down query.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionSubagentsParams {
    pub session_id: String,
}

/// Structured outcome of a finished subagent run.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SubagentResultInfo {
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub findings: Vec<String>,
    #[serde(default)]
    pub diff_summary: String,
    #[serde(default)]
    pub artifacts: Vec<String>,
    #[serde(default)]
    pub duration_seconds: f64,
    #[serde(default)]
    pub error: Option<String>,
}

/// One subagent record as the server's SubagentManager holds it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SubagentInfo {
    pub subagent_id: String,
    #[serde(default)]
    pub parent_task_id: String,
    #[serde(default)]
    pub role: String,
    #[serde(default)]
    pub goal: String,
    #[serde(default)]
    pub depth: u32,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub started_at: f64,
    #[serde(default)]
    pub ended_at: Option<f64>,
    #[serde(default)]
    pub interrupted: bool,
    #[serde(default)]
    pub tool_calls_count: u64,
    #[serde(default)]
    pub result: Option<SubagentResultInfo>,
}

impl SubagentInfo {
    /// True while the run is still in flight (the modal shows a spinner).
    pub fn is_running(&self) -> bool {
        matches!(self.status.as_str(), "pending" | "running")
    }

    /// Wall-clock seconds the run has taken, frozen once it ends.
    pub fn elapsed_seconds(&self, now_epoch: f64) -> u64 {
        // The server sends 0.0 when it never recorded a start; measuring from
        // the epoch would print a billion-second run.
        if self.started_at <= 0.0 {
            return 0;
        }
        let end = self.ended_at.unwrap_or(now_epoch);
        (end - self.started_at).max(0.0).round() as u64
    }
}

/// Response returned from `session/subagents`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionSubagentsResponse {
    pub session_id: String,
    #[serde(default)]
    pub subagents: Vec<SubagentInfo>,
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn team_runtime_status_and_events_deserialize_from_acp() {
        let status: TeamRuntimeStatus = serde_json::from_value(serde_json::json!({
            "running": true, "team_id": "team_1", "project_session_id": "proj_1",
            "local_device_id": "dev_a", "mode": "TEAM_PRIMARY_HOST", "host_epoch": 2,
            "primary_device_record_id": "dev_a", "committed_turn_seq": 4,
            "applied_turn_seq": 3, "pending_turns": 1,
            "peers": [{"device_record_id": "dev_b", "role": "developer",
                       "host_eligible": true, "transport": "relay", "closed": false, "pending_turns": 1,
                       "pending_scopes": 2, "pending_activities": 3,
                       "activity_queue": 4, "pending_queries": 5, "pending_approvals": 1,
                       "receiving_turn": true, "remote_role": "coordinator"}],
            "connecting": ["dev_c"],
            "local_role": "owner",
            "approvals": {"incoming": [], "outgoing": [],
                          "local_device_id": "dev_a", "local_role": "owner"}
        })).unwrap();
        assert_eq!(status.host_epoch, 2);
        assert_eq!(status.peers[0].transport.as_deref(), Some("relay"));
        assert_eq!(status.peers[0].pending_scopes, 2);
        assert_eq!(status.peers[0].pending_activities, 3);
        assert_eq!(status.peers[0].activity_queue, 4);
        assert_eq!(status.peers[0].pending_queries, 5);
        assert_eq!(status.peers[0].pending_approvals, 1);
        assert!(status.peers[0].host_eligible);
        assert!(status.peers[0].receiving_turn);
        assert_eq!(status.local_role.as_deref(), Some("owner"));
        assert_eq!(status.approvals.unwrap().local_role, "owner");
        assert_eq!(status.peers[0].remote_role.as_deref(), Some("coordinator"));
        let event: TeamEvent = serde_json::from_value(serde_json::json!({
            "kind": "team/turn_committed", "team_id": "team_1", "project_session_id": "proj_1",
            "host_epoch": 2, "turn_seq": 4, "author_device_record_id": "dev_b"
        }))
        .unwrap();
        assert_eq!(event.turn_seq, Some(4));
        assert_eq!(event.team_id.as_deref(), Some("team_1"));
        assert_eq!(event.author_device_record_id.as_deref(), Some("dev_b"));
    }

    #[test]
    fn team_handoff_and_approval_models_round_trip_without_raw_arguments() {
        let handoff = TeamHandoffParams {
            project_session_id: "proj_1".into(),
            target_device_id: "dev_b".into(),
        };
        let restored: TeamHandoffParams =
            serde_json::from_value(serde_json::to_value(&handoff).unwrap()).unwrap();
        assert_eq!(restored, handoff);

        let request = TeamApprovalRequest {
            request_id: "approval_1".into(),
            project_session_id: "proj_1".into(),
            host_epoch: 4,
            task_id: "task_1".into(),
            tool_name: "shell".into(),
            risk_class: "R3".into(),
            args_sha256: "b".repeat(64),
            summary: "Run the test suite".into(),
            created_at: 1_800_000_000,
            expires_at: 1_800_000_120,
            author_device_record_id: "dev_a".into(),
        };
        let status = TeamApprovalStatus {
            incoming: vec![request.clone()],
            outgoing: vec![],
            local_device_id: "dev_b".into(),
            local_role: "developer".into(),
        };
        let value = serde_json::to_value(&status).unwrap();
        assert!(value.get("arguments").is_none());
        assert!(value["incoming"][0].get("arguments").is_none());
        assert_eq!(value["incoming"][0]["args_sha256"], "b".repeat(64));
        let restored: TeamApprovalStatus = serde_json::from_value(value).unwrap();
        assert_eq!(restored, status);

        let params = TeamApprovalRespondParams {
            project_session_id: "proj_1".into(),
            request_id: request.request_id,
            decision: "APPROVE".into(),
        };
        let value = serde_json::to_value(&params).unwrap();
        assert_eq!(value["decision"], "APPROVE");
        let response = TeamApprovalResponse {
            accepted: true,
            request_id: "approval_1".into(),
            decision: "APPROVE".into(),
            duplicate: Some(false),
        };
        let restored: TeamApprovalResponse =
            serde_json::from_value(serde_json::to_value(&response).unwrap()).unwrap();
        assert_eq!(restored, response);
    }

    #[test]
    fn team_fastlane_models_round_trip() {
        let event = TeamActivityEvent {
            version: 1,
            event_id: "event_1".into(),
            kind: "INTENT_CLAIM".into(),
            project_session_id: "proj_1".into(),
            host_epoch: 2,
            author_device_record_id: "dev_a".into(),
            created_at: 1_800_000_000,
            summary: "Edit parser".into(),
            paths: vec!["src/parser.py".into()],
            symbols: vec!["parse".into()],
            data: serde_json::json!({"task_id": "task_1", "claim_id": "claim_1", "ttl_seconds": 60}),
        };
        let lock = TeamScopeLock {
            event: event.clone(),
            expires_at: 1_800_000_060,
            conflicts: true,
        };
        let value = serde_json::to_value(&lock).unwrap();
        assert_eq!(value["event_id"], "event_1");
        assert_eq!(value["data"]["claim_id"], "claim_1");
        let restored: TeamScopeLock = serde_json::from_value(value).unwrap();
        assert_eq!(restored, lock);

        let query = TeamPeerQueryResult {
            accepted: true,
            request_id: "a".repeat(32),
            device_record_id: "dev_b".into(),
            answer: "Use the canonical parser.".into(),
            cached: true,
            shared: false,
        };
        let restored: TeamPeerQueryResult =
            serde_json::from_value(serde_json::to_value(&query).unwrap()).unwrap();
        assert_eq!(restored, query);
    }

    #[test]
    fn test_request_id_serialization() {
        let n = RequestId::Number(42);
        let s = RequestId::String("req_1".to_string());

        assert_eq!(serde_json::to_string(&n).unwrap(), "42");
        assert_eq!(serde_json::to_string(&s).unwrap(), "\"req_1\"");

        let de_n: RequestId = serde_json::from_str("42").unwrap();
        assert_eq!(de_n, RequestId::Number(42));

        let de_s: RequestId = serde_json::from_str("\"abc\"").unwrap();
        assert_eq!(de_s, RequestId::String("abc".to_string()));
    }

    #[test]
    fn test_jsonrpc_request_response_roundtrip() {
        let req = JsonRpcRequest::new(1, "initialize", None);
        let req_json = serde_json::to_string(&req).unwrap();
        assert!(req_json.contains("\"jsonrpc\":\"2.0\""));
        assert!(req_json.contains("\"method\":\"initialize\""));

        let resp = JsonRpcResponse::success(
            Some(RequestId::Number(1)),
            serde_json::json!({"status": "ok"}),
        );
        let resp_json = serde_json::to_string(&resp).unwrap();
        assert!(resp.is_success());
        assert!(resp_json.contains("\"result\":{\"status\":\"ok\"}"));
    }

    #[test]
    fn test_initialize_response_deserialization() {
        let raw = r#"{
            "protocolVersion": "2024-11-05",
            "capabilities": {
                "session": {
                    "streaming": true,
                    "cancel": true,
                    "history": true
                },
                "tools": {
                    "listChanged": false
                },
                "prompts": {}
            },
            "serverInfo": {
                "name": "HEX",
                "version": "0.20.1"
            }
        }"#;

        let init_resp: InitializeResponse = serde_json::from_str(raw).unwrap();
        assert_eq!(init_resp.protocol_version, "2024-11-05");
        assert_eq!(init_resp.server_info.name, "HEX");
        assert!(init_resp.capabilities.session.streaming);
        assert!(!init_resp.capabilities.tools.list_changed);
    }

    #[test]
    fn test_config_settings_schema_and_revision_deserialize() {
        let response: ConfigGetResponse = serde_json::from_value(serde_json::json!({
            "path": "/ws/config.yaml",
            "workspace": "/ws",
            "dataDir": "/ws/.hex/data",
            "config": {"runtime": {"maxTurns": 90}},
            "options": {},
            "schema": {
                "version": 1,
                "fields": {
                    "model.cloudProvider": {
                        "kind": "text",
                        "required": true,
                        "maxLength": 500
                    },
                    "model.reasoningEffort": {
                        "kind": "choice",
                        "options": ["low", "high"]
                    },
                    "runtime.maxTurns": {"kind": "int", "min": 1, "max": 1000}
                }
            },
            "revision": "sha256:abc"
        }))
        .unwrap();

        let schema = response.schema.unwrap();
        assert_eq!(schema.version, 1);
        let provider = &schema.fields["model.cloudProvider"];
        assert_eq!(provider.kind, ConfigSettingKind::Text);
        assert_eq!(provider.required, Some(true));
        assert_eq!(provider.max_length, Some(500));
        let turns = &schema.fields["runtime.maxTurns"];
        assert_eq!(turns.kind, ConfigSettingKind::Int);
        assert_eq!(turns.min, Some(1));
        assert_eq!(turns.max, Some(1000));
        assert_eq!(response.revision.as_deref(), Some("sha256:abc"));
    }

    #[test]
    fn test_legacy_config_response_has_no_schema_or_revision() {
        let response: ConfigGetResponse = serde_json::from_value(serde_json::json!({
            "path": "/ws/config.yaml",
            "workspace": "/ws",
            "dataDir": "/ws/.hex/data",
            "config": {},
            "options": {}
        }))
        .unwrap();
        assert!(response.schema.is_none());
        assert!(response.revision.is_none());
    }

    #[test]
    fn test_config_schema_rejects_unknown_setting_kind() {
        let result = serde_json::from_value::<ConfigSettingSpec>(serde_json::json!({
            "kind": "secret"
        }));
        assert!(result.is_err());
    }

    #[test]
    fn test_provider_credential_contract_deserializes_without_values() {
        let response: ProvidersListResponse = serde_json::from_value(serde_json::json!({
            "storage": {"path": "/home/operator/.hex/credentials.env", "scope": "config_dir"},
            "providers": [{
                "id": "anthropic",
                "name": "Anthropic",
                "category": "featured",
                "requiresApiKey": true,
                "credentialEnvVar": "ANTHROPIC_API_KEY",
                "credentialConfigured": true,
                "credentialSource": "credentials_file",
                "credentialWritable": true,
                "baseUrlEnvVar": "ANTHROPIC_BASE_URL",
                "defaultBaseUrl": "https://api.anthropic.com/v1",
                "signupUrl": "https://console.anthropic.com/settings/keys",
                "description": "Claude API"
            }]
        }))
        .unwrap();

        assert_eq!(response.providers.len(), 1);
        let provider = &response.providers[0];
        assert_eq!(
            provider.credential_env_var.as_deref(),
            Some("ANTHROPIC_API_KEY")
        );
        assert_eq!(
            provider.credential_source,
            ProviderCredentialSource::CredentialsFile
        );
        assert!(provider.credential_configured);
        assert!(provider.credential_writable);
        let serialized = serde_json::to_value(&response).unwrap();
        assert!(serialized["providers"][0].get("credential").is_none());
        assert!(serialized["providers"][0].get("credentialValue").is_none());
    }

    #[test]
    fn test_session_list_accepts_runtime_and_camel_case_creation_times() {
        let base = serde_json::json!({
            "sessionId": "ses_1",
            "cwd": "/workspace",
            "model": "claude-3-7-sonnet",
            "turns": 1
        });
        let mut runtime_payload = base.clone();
        runtime_payload["created_at"] = serde_json::json!(123.5);
        let runtime_item: SessionListItem = serde_json::from_value(runtime_payload).unwrap();
        assert_eq!(runtime_item.created_at, Some(123.5));

        let mut camel_payload = base;
        camel_payload["createdAt"] = serde_json::json!(456.0);
        let camel_item: SessionListItem = serde_json::from_value(camel_payload).unwrap();
        assert_eq!(camel_item.created_at, Some(456.0));

        let serialized = serde_json::to_value(runtime_item).unwrap();
        assert_eq!(serialized["createdAt"], serde_json::json!(123.5));
        assert!(serialized.get("created_at").is_none());

        let missing: SessionListItem = serde_json::from_value(serde_json::json!({
            "sessionId": "ses_unknown",
            "cwd": "/workspace",
            "model": "claude-3-7-sonnet",
            "turns": 1
        }))
        .unwrap();
        assert_eq!(missing.created_at, None);
    }

    #[test]
    fn test_session_prompt_response_deserialization() {
        let raw = r#"{
            "sessionId": "acp_sess_12345",
            "status": "completed",
            "content": [
                {
                    "type": "text",
                    "text": "Hello, world!"
                }
            ],
            "taskId": "tsk_acp_67890"
        }"#;

        let resp: SessionPromptResponse = serde_json::from_str(raw).unwrap();
        assert_eq!(resp.session_id, "acp_sess_12345");
        assert_eq!(resp.text_content(), "Hello, world!");
        assert!(resp.is_completed());
        assert_eq!(resp.task_id.as_deref(), Some("tsk_acp_67890"));
    }

    #[test]
    fn test_tools_list_response_roundtrip() {
        let raw = r#"{
            "tools": [
                {
                    "name": "read_file",
                    "description": "Read file contents",
                    "parameters": {"type": "object"},
                    "risk_class": "R0"
                }
            ]
        }"#;

        let tools: ToolsListResponse = serde_json::from_str(raw).unwrap();
        assert_eq!(tools.tools.len(), 1);
        assert_eq!(tools.tools[0].name, "read_file");
        assert_eq!(tools.tools[0].risk_class.as_deref(), Some("R0"));
    }

    #[test]
    fn test_tool_policy_response_roundtrip() {
        let raw = serde_json::json!({
            "tools": [{
                "name": "write_file",
                "description": "Write a file",
                "parameters": {"type": "object"},
                "risk_class": "R2",
                "policy_mode": "ask",
                "policy_default": false,
                "policy_writable": true
            }],
            "revision": "sha256:abc"
        });
        let response: ToolsPolicyResponse = serde_json::from_value(raw.clone()).unwrap();
        assert_eq!(response.tools[0].definition.name, "write_file");
        assert_eq!(response.tools[0].policy_mode, ToolPolicyMode::Ask);
        assert!(!response.tools[0].policy_default);
        assert_eq!(serde_json::to_value(response).unwrap(), raw);

        let mutation: ToolPolicyMutationResponse = serde_json::from_value(serde_json::json!({
            "tools": [],
            "revision": "sha256:def",
            "changed": ["write_file"]
        }))
        .unwrap();
        assert_eq!(mutation.changed, vec!["write_file"]);
    }

    #[test]
    fn test_session_load_response_with_history() {
        let raw = r#"{
            "sessionId": "acp_sess_12345",
            "cwd": "/tmp/ws",
            "model": "gemini-2.5-pro",
            "historyCount": 1,
            "history": [
                {
                    "task_id": "tsk_acp_1",
                    "prompt": "hello",
                    "response": "hi there",
                    "status": "completed",
                    "duration": 0.5
                }
            ]
        }"#;
        let resp: SessionLoadResponse = serde_json::from_str(raw).unwrap();
        assert_eq!(resp.history_count, 1);
        assert_eq!(resp.history.len(), 1);
        assert_eq!(resp.history[0].prompt, "hello");
        assert_eq!(resp.history[0].response, "hi there");
        assert_eq!(resp.history[0].task_id.as_deref(), Some("tsk_acp_1"));
    }

    #[test]
    fn paged_history_preserves_full_lengths_and_older_cursor() {
        let page: PagedSessionLoad = serde_json::from_value(serde_json::json!({
            "sessionId": "ses_1", "cwd": "/tmp", "model": "fixture",
            "historyCount": 100, "nextBefore": 99,
            "history": [{"turnIndex": 99, "task_id": "tsk_99", "prompt": "hello", "response": "世界", "status": "completed", "promptChars": 5000, "responseChars": 9000}]
        })).unwrap();
        assert_eq!(page.page.history_count, 100);
        assert_eq!(page.page.next_before, Some(99));
        assert_eq!(page.page.history[0].turn_index, 99);
        assert_eq!(page.page.history[0].turn.task_id.as_deref(), Some("tsk_99"));
        assert_eq!(page.page.history[0].response_chars, 9000);
    }

    #[test]
    fn test_session_load_response_without_history_field() {
        let raw = r#"{
            "sessionId": "acp_sess_12345",
            "cwd": "/tmp/ws",
            "model": "default",
            "historyCount": 0
        }"#;
        let resp: SessionLoadResponse = serde_json::from_str(raw).unwrap();
        assert!(resp.history.is_empty());
    }

    #[test]
    fn tool_update_diff_is_optional_on_the_wire() {
        let without: ToolUpdate = serde_json::from_value(serde_json::json!({
            "eventType": "complete",
            "toolId": "t1",
            "callId": "c1",
            "payload": "wrote file"
        }))
        .unwrap();
        assert!(without.diff.is_none());

        let with: ToolUpdate = serde_json::from_value(serde_json::json!({
            "eventType": "complete",
            "toolId": "t1",
            "callId": "c1",
            "payload": "wrote file",
            "diff": "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-old\n+new"
        }))
        .unwrap();
        assert_eq!(
            with.diff.as_deref(),
            Some("--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-old\n+new")
        );

        let serialized = serde_json::to_value(&without).unwrap();
        assert!(serialized.get("diff").is_none());
    }

    #[test]
    fn session_prompt_attachments_roundtrip() {
        let plain = SessionPromptParams::new_text("ses_1", "hi");
        let plain_json = serde_json::to_value(&plain).unwrap();
        assert!(plain_json.get("attachments").is_none());
        assert!(plain_json.get("project_session_id").is_none());
        assert!(plain_json.get("projectSessionId").is_none());

        let mut attached = SessionPromptParams::new_text_with_attachments(
            "ses_1",
            "review this",
            vec!["C:/tmp/a.py".to_string(), "C:/tmp/b.md".to_string()],
        );
        attached.project_session_id = Some("proj_team_1".into());
        let attached_json = serde_json::to_value(&attached).unwrap();
        assert_eq!(
            attached_json.get("attachments").unwrap(),
            &serde_json::json!(["C:/tmp/a.py", "C:/tmp/b.md"])
        );
        assert_eq!(
            attached_json.get("project_session_id").unwrap(),
            &serde_json::json!("proj_team_1")
        );
        assert!(attached_json.get("projectSessionId").is_none());

        let de: SessionPromptParams = serde_json::from_value(attached_json).unwrap();
        assert_eq!(de.attachments.len(), 2);
        assert_eq!(de.project_session_id.as_deref(), Some("proj_team_1"));
    }

    #[test]
    fn extension_contract_uses_camel_case_without_secret_values() {
        let summary: ExtensionSummary = serde_json::from_value(serde_json::json!({
            "id": "com.example.demo",
            "name": "Demo",
            "description": "Example extension",
            "version": "1.0.0",
            "category": "Coding",
            "author": "Example",
            "homepage": "",
            "license": "Apache-2.0",
            "permissions": ["secrets"],
            "enabled": false,
            "status": "candidate",
            "sourceKind": "local",
            "sourceRef": "/tmp/demo",
            "manifestSha256": "sha256:abc",
            "skillCount": 1,
            "serverCount": 0,
            "secretCount": 1,
            "installedAt": "2026-11-29T00:00:00Z",
            "updatedAt": "2026-11-29T00:00:00Z"
        }))
        .unwrap();
        assert_eq!(summary.source_kind, "local");
        assert_eq!(summary.secret_count, 1);
        let serialized = serde_json::to_value(&summary).unwrap();
        assert_eq!(serialized["manifestSha256"], "sha256:abc");
        assert!(serialized.get("manifest_sha256").is_none());

        let detail: ExtensionDetail = serde_json::from_value(serde_json::json!({
            "id": "com.example.demo",
            "name": "Demo",
            "description": "Example extension",
            "version": "1.0.0",
            "category": "Coding",
            "author": "Example",
            "homepage": "",
            "license": "Apache-2.0",
            "permissions": ["secrets"],
            "enabled": false,
            "status": "candidate",
            "sourceKind": "local",
            "sourceRef": "/tmp/demo",
            "manifestSha256": "sha256:abc",
            "skillCount": 0,
            "serverCount": 0,
            "secretCount": 1,
            "installedAt": "2026-11-29T00:00:00Z",
            "updatedAt": "2026-11-29T00:00:00Z",
            "manifest": {"id": "com.example.demo", "secrets": [{"key": "api_key"}]},
            "skills": [],
            "servers": [],
            "secrets": [{"key": "api_key", "label": "API key", "required": true, "description": "", "configured": true}],
            "health": {"status": "disabled", "servers": [], "missingSecrets": []}
        }))
        .unwrap();
        assert_eq!(detail.summary.id, "com.example.demo");
        assert!(detail.secrets[0].configured);
        let serialized = serde_json::to_value(&detail).unwrap();
        let text = serialized.to_string();
        assert!(!text.contains("credential"));
        assert!(!text.contains("secretValue"));
        assert_eq!(
            serialized["health"]["missingSecrets"],
            serde_json::json!([])
        );
    }

    #[test]
    fn extension_write_only_credential_params_serialize() {
        let params = ExtensionCredentialSetParams {
            extension_id: "com.example.demo".into(),
            key: "api_key".into(),
            credential: "not-for-logs".into(),
        };
        let value = serde_json::to_value(&params).unwrap();
        assert_eq!(value["extensionId"], "com.example.demo");
        assert_eq!(value["credential"], "not-for-logs");

        let enabled = ExtensionSetEnabledParams {
            extension_id: "com.example.demo".into(),
            enabled: true,
            approve: Some(true),
            expected_revision: Some("sha256:abc".into()),
        };
        let value = serde_json::to_value(&enabled).unwrap();
        assert_eq!(value["expectedRevision"], "sha256:abc");
        assert_eq!(value["approve"], true);
    }

    #[test]
    fn mcp_server_contract_round_trips() {
        let response: McpServersResponse = serde_json::from_value(serde_json::json!({
            "servers": [{
                "id": "docs",
                "transport": "stdio",
                "command": ["npx", "-y", "docs-mcp"],
                "url": "",
                "env": {"DOCS_TOKEN": "plain"},
                "scope": "global",
                "registered": true,
                "toolCount": 2,
                "tools": ["docs__search", "docs__fetch"]
            }],
            "revision": "sha256:abc",
            "configPath": "/home/u/.hex/config.yaml",
            "projectConfigPath": "/ws/.hex/config.yaml",
            "workspace": "/ws"
        }))
        .unwrap();
        assert_eq!(response.servers[0].env["DOCS_TOKEN"], "plain");
        assert_eq!(response.servers[0].tools.len(), 2);
        let serialized = serde_json::to_value(&response).unwrap();
        assert_eq!(serialized["servers"][0]["toolCount"], 2);
        assert!(serialized["servers"][0].get("cwd").is_none());
        assert!(serialized["servers"][0].get("error").is_none());

        let save: McpServerSaveParams = serde_json::from_value(serde_json::json!({
            "id": "remote",
            "scope": "project",
            "transport": "http",
            "url": "https://mcp.example.test/sse",
            "env": {"Authorization": "Bearer x"},
            "previousId": "old"
        }))
        .unwrap();
        assert_eq!(save.transport, "http");
        assert!(save.command.is_empty());
        let serialized = serde_json::to_value(&save).unwrap();
        assert_eq!(serialized["previousId"], "old");
        assert!(serialized.get("cwd").is_none());
    }

    #[test]
    fn cloud_task_contract_round_trips() {
        let response: CloudTasksResponse = serde_json::from_value(serde_json::json!({
            "tasks": [{
                "taskId": "tsk_abc123",
                "status": "COMPLETED",
                "priority": "standard",
                "attempts": 1,
                "tokensUsed": 1200,
                "createdAt": 1_800_000_000,
                "updatedAt": 1_800_000_060,
                "cancelRequested": false,
                "encryptedPayloadRef": "r2://bucket/job.enc",
                "encryptedResultRef": "r2://bucket/result.enc",
                "maxWallSeconds": 900,
                "maxTokens": 200000,
                "allowNetwork": false
            }]
        }))
        .unwrap();
        let [task] = response.tasks.as_slice() else {
            panic!("expected one task");
        };
        assert_eq!(task.status, "COMPLETED");
        assert_eq!(task.encrypted_result_ref.as_deref(), Some("r2://bucket/result.enc"));
        let serialized = serde_json::to_value(&response).unwrap();
        assert_eq!(serialized["tasks"][0]["tokensUsed"], 1200);
        assert!(serialized["tasks"][0].get("errorCode").is_none());

        let params = CloudTaskSubmitParams::new("r2://bucket/job.enc");
        let value = serde_json::to_value(&params).unwrap();
        assert_eq!(value["priority"], "standard");
        assert_eq!(value["maxWallSeconds"], 900);
        assert_eq!(value["resultTtlSeconds"], 86_400);
        assert_eq!(value["allowNetwork"], false);
        let restored: CloudTaskSubmitParams = serde_json::from_value(value).unwrap();
        assert_eq!(restored, params);

        let cancel = CloudTaskCancelParams {
            task_id: "tsk_abc123".into(),
        };
        let value = serde_json::to_value(&cancel).unwrap();
        assert_eq!(value["taskId"], "tsk_abc123");
    }

    #[test]
    fn extension_marketplace_contract_uses_camel_case_and_ref() {
        let local = ExtensionInstallParams {
            path: Some("/tmp/demo".into()),
            ..Default::default()
        };
        let local_json = serde_json::to_value(&local).unwrap();
        assert_eq!(local_json["path"], "/tmp/demo");
        assert!(local_json.get("source").is_none());

        let remote = ExtensionInstallParams {
            source: Some(ExtensionSource {
                kind: "git".into(),
                url: Some("https://github.com/example/demo.git".into()),
                git_ref: Some("a".repeat(40)),
                path: Some(".".into()),
                ..Default::default()
            }),
            enable: Some(false),
            expected_revision: Some("sha256:abc".into()),
            ..Default::default()
        };
        let remote_json = serde_json::to_value(&remote).unwrap();
        assert_eq!(remote_json["source"]["ref"], "a".repeat(40));
        assert!(remote_json["source"].get("registryUrl").is_none());
        assert!(remote_json["source"].get("gitRef").is_none());
        assert!(remote_json.get("path").is_none());
        let decoded: ExtensionInstallParams = serde_json::from_value(remote_json).unwrap();
        assert_eq!(decoded, remote);

        let search: ExtensionSearchResponse = serde_json::from_value(serde_json::json!({
            "entries": [{
                "id": "io.github.example.weather", "name": "Weather",
                "description": "Public forecasts", "version": "1.2.3",
                "author": "io.github.example", "homepage": "", "category": "Connectors",
                "permissions": ["mcp:http", "secrets"],
                "source": {"kind": "mcp-registry", "serverName": "io.github.example/weather", "version": "1.2.3"},
                "installable": true, "unavailableReason": "", "updatedAt": "2026-11-29T00:00:00Z"
            }],
            "nextCursor": "opaque", "sources": [{"id": "official", "name": "Official MCP Registry", "kind": "mcp-registry"}],
            "revision": "sha256:abc"
        })).unwrap();
        assert_eq!(search.next_cursor.as_deref(), Some("opaque"));
        assert_eq!(search.entries[0].source.server_name.as_deref(), Some("io.github.example/weather"));
        let serialized = serde_json::to_value(&search).unwrap();
        assert_eq!(serialized["nextCursor"], "opaque");
        assert!(serialized.get("next_cursor").is_none());

        let lock: ExtensionLockDocument = serde_json::from_value(serde_json::json!({
            "version": 1, "revision": "sha256:abc", "extensions": {
                "io.github.example.weather": {
                    "version": "1.2.3", "sourceKind": "registry", "sourceRef": "https://registry.example.com#io.github.example/weather@1.2.3",
                    "manifestSha256": "b".repeat(64), "enabled": false,
                    "source": {"kind": "mcp-registry", "registryUrl": "https://registry.example.com", "serverName": "io.github.example/weather", "version": "1.2.3"}
                }
            }
        })).unwrap();
        assert_eq!(lock.extensions.len(), 1);
        let serialized = serde_json::to_value(&lock).unwrap();
        assert_eq!(serialized["extensions"]["io.github.example.weather"]["manifestSha256"], "b".repeat(64));
        assert!(serialized.get("manifest_sha256").is_none());
    }

    #[test]
    fn extension_presentation_contract_is_typed_camel_case_and_owner_bound() {
        let presentation: ExtensionPresentation = serde_json::from_value(serde_json::json!({
            "themes": [{
                "extensionId": "com.example.demo", "id": "demo-dark", "name": "Demo Dark",
                "description": "Native tokens", "colors": {"accent": "#8fbf93", "textMuted": "#cccccc"}
            }],
            "structuredCards": [{
                "extensionId": "com.example.demo", "toolName": "ext:com.example.demo:docs__read",
                "title": "Docs", "fields": [{"label": "Path", "path": "document.path", "type": "text"}]
            }]
        }))
        .unwrap();
        let serialized = serde_json::to_value(&presentation).unwrap();
        assert_eq!(serialized["themes"][0]["extensionId"], "com.example.demo");
        assert_eq!(serialized["themes"][0]["colors"]["textMuted"], "#cccccc");
        assert_eq!(serialized["structuredCards"][0]["toolName"], "ext:com.example.demo:docs__read");
        assert_eq!(serialized["structuredCards"][0]["fields"][0]["type"], "text");
        assert!(serialized.get("structured_cards").is_none());
        assert!(presentation.card_for_tool("ext:com.example.demo:docs__read").is_some());
        assert!(presentation.card_for_tool("ext:other:docs__read").is_none());
        assert!(presentation.card_for_tool("read_file").is_none());

        let legacy: ExtensionsListResponse = serde_json::from_value(serde_json::json!({
            "extensions": [], "revision": "sha256:abc"
        }))
        .unwrap();
        assert_eq!(legacy.presentation, ExtensionPresentation::default());
    }

    #[test]
    fn initialize_advertises_extension_features() {
        let response = InitializeResponse {
            protocol_version: "2024-11-05".into(),
            protocol_dialect: Some("hex-private-acp/1".into()),
            hex_contract_version: Some(1),
            capabilities: ServerCapabilities {
                session: SessionCapabilities {
                    streaming: true,
                    cancel: true,
                    history: true,
                },
                tools: ToolsCapabilities {
                    list_changed: false,
                },
                prompts: None,
                features: vec![
                    HEX_FEATURE_EXTENSIONS_LIST.into(),
                    HEX_FEATURE_EXTENSIONS_READ.into(),
                    HEX_FEATURE_EXTENSIONS_WRITE.into(),
                    HEX_FEATURE_EXTENSIONS_CREDENTIALS_WRITE.into(),
                    HEX_FEATURE_EXTENSIONS_HEALTH.into(),
                    HEX_FEATURE_EXTENSIONS_DISCOVERY.into(),
                ],
            },
            server_info: ServerInfo {
                name: "HEX".into(),
                version: "0.22.0".into(),
            },
        };
        assert!(response.supports_extensions_list());
        assert!(response.supports_extensions_read());
        assert!(response.supports_extensions_write());
        assert!(response.supports_extensions_credentials_write());
        assert!(response.supports_extensions_health());
        assert!(response.supports_extensions_discovery());
        assert_eq!(JSONRPC_EXTENSION_REVISION_CONFLICT, -32002);
    }

    #[test]
    fn telemetry_and_update_check_models_round_trip() {
        let mut params = CloudUpdateCheckParams {
            channel: Some("beta".into()),
            platform: Some("darwin-arm64".into()),
            ..Default::default()
        };
        params
            .installed_versions
            .insert("hex-desktop".into(), "0.1.0".into());
        let value = serde_json::to_value(&params).unwrap();
        assert_eq!(value["installed_versions"]["hex-desktop"], "0.1.0");
        assert_eq!(value["channel"], "beta");
        let restored: CloudUpdateCheckParams = serde_json::from_value(value.clone()).unwrap();
        assert_eq!(restored, params);
        assert_eq!(serde_json::to_value(CloudUpdateCheckParams::default()).unwrap(), serde_json::json!({}));

        let status: CloudTelemetryStatus =
            serde_json::from_value(serde_json::json!({"enabled": true, "base_url": "https://api.example"}))
                .unwrap();
        assert!(status.enabled);
        assert_eq!(status.base_url, "https://api.example");

        let mut event = CloudTelemetryEvent {
            kind: "cold_start".into(),
            component: Some("hex-desktop".into()),
            version: Some("0.1.0".into()),
            os: Some("darwin".into()),
            enabled: Some(true),
            ..Default::default()
        };
        event
            .metrics
            .insert("duration_ms".into(), serde_json::json!(812.0));
        let value = serde_json::to_value(&event).unwrap();
        assert_eq!(value["kind"], "cold_start");
        assert_eq!(value["metrics"]["duration_ms"], 812.0);
        let restored: CloudTelemetryEvent = serde_json::from_value(value).unwrap();
        assert_eq!(restored, event);

        let receipt: CloudTelemetryReceipt =
            serde_json::from_value(serde_json::json!({"accepted": false, "reason": "telemetry_disabled"}))
                .unwrap();
        assert!(!receipt.accepted);
        assert_eq!(receipt.reason.as_deref(), Some("telemetry_disabled"));
    }
}
