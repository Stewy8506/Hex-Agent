//! Integration test suite for `hex-protocol`.

use std::collections::HashMap;
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::Mutex;

use hex_protocol::{
    AcpClient, ClientInfo, DiffLineType, InitializeResponse, JsonRpcRequest,
    ProviderCredentialSource, SessionNewResponse, SessionPromptResponse, UnifiedDiff,
    HEX_CONTRACT_VERSION, HEX_FEATURE_PROVIDERS_LIST, HEX_FEATURE_PROVIDER_CREDENTIALS_WRITE,
    HEX_FEATURE_SETTINGS_READ, HEX_FEATURE_SETTINGS_WRITE, JSONRPC_CONFIG_REVISION_CONFLICT,
};

#[tokio::test]
async fn test_full_session_lifecycle() {
    let (client_read, mut server_write) = tokio::io::duplex(8192);
    let (server_read, client_write) = tokio::io::duplex(8192);

    let client = AcpClient::from_streams(client_read, client_write);

    // Mock ACP server loop
    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let sessions = Arc::new(Mutex::new(HashMap::new()));

        while let Ok(Some(line)) = lines.next_line().await {
            let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();

            match req.method.as_str() {
                "initialize" => {
                    assert_eq!(
                        req.params.as_ref().unwrap()["hexContractVersion"],
                        HEX_CONTRACT_VERSION
                    );
                    let resp = serde_json::json!({
                        "jsonrpc": "2.0",
                        "id": req.id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "protocolDialect": "hex-private-acp/1",
                            "hexContractVersion": HEX_CONTRACT_VERSION,
                            "capabilities": {
                                "session": {"streaming": true, "cancel": true, "history": true},
                                "tools": {"listChanged": false},
                                "prompts": {},
                                "features": [
                                    HEX_FEATURE_SETTINGS_READ,
                                    HEX_FEATURE_SETTINGS_WRITE,
                                    HEX_FEATURE_PROVIDERS_LIST,
                                    HEX_FEATURE_PROVIDER_CREDENTIALS_WRITE
                                ]
                            },
                            "serverInfo": {"name": "HEX", "version": "0.20.1"}
                        }
                    });
                    server_write
                        .write_all(
                            format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes(),
                        )
                        .await
                        .unwrap();
                }
                "session/new" => {
                    let sess_id = "acp_sess_test123";
                    sessions.lock().await.insert(sess_id.to_string(), true);
                    let resp = serde_json::json!({
                        "jsonrpc": "2.0",
                        "id": req.id,
                        "result": {
                            "sessionId": sess_id,
                            "cwd": "/workspace",
                            "model": "default"
                        }
                    });
                    server_write
                        .write_all(
                            format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes(),
                        )
                        .await
                        .unwrap();
                }
                "session/prompt" => {
                    let resp = serde_json::json!({
                        "jsonrpc": "2.0",
                        "id": req.id,
                        "result": {
                            "sessionId": "acp_sess_test123",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Code refactored successfully."
                                }
                            ],
                            "taskId": "tsk_123"
                        }
                    });
                    server_write
                        .write_all(
                            format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes(),
                        )
                        .await
                        .unwrap();
                }
                "tools/list" => {
                    let resp = serde_json::json!({
                        "jsonrpc": "2.0",
                        "id": req.id,
                        "result": {
                            "tools": [
                                {
                                    "name": "run_command",
                                    "description": "Run shell command",
                                    "parameters": {"type": "object"},
                                    "risk_class": "R2"
                                }
                            ]
                        }
                    });
                    server_write
                        .write_all(
                            format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes(),
                        )
                        .await
                        .unwrap();
                }
                "session/cancel" => {
                    let resp = serde_json::json!({
                        "jsonrpc": "2.0",
                        "id": req.id,
                        "result": {
                            "sessionId": "acp_sess_test123",
                            "cancelled": true
                        }
                    });
                    server_write
                        .write_all(
                            format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes(),
                        )
                        .await
                        .unwrap();
                }
                _ => {}
            }
        }
    });

    // 1. Initialize
    let init_res: InitializeResponse = client
        .initialize(Some(ClientInfo {
            name: "TestClient".to_string(),
            version: "1.0.0".to_string(),
        }))
        .await
        .unwrap();
    assert_eq!(init_res.server_info.name, "HEX");
    assert_eq!(
        init_res.protocol_dialect.as_deref(),
        Some("hex-private-acp/1")
    );
    assert_eq!(init_res.hex_contract_version, Some(HEX_CONTRACT_VERSION));
    assert!(init_res.supports_settings_read());
    assert!(init_res.supports_settings_write());
    assert!(init_res.supports_providers_list());
    assert!(init_res.supports_provider_credentials_write());
    assert!(!init_res.supports_feature("settings.schema"));
    assert!(init_res.capabilities.session.streaming);
    assert!(client.supports_feature(HEX_FEATURE_SETTINGS_READ).await);
    assert_eq!(client.negotiated_contract().await.unwrap(), init_res);

    // 2. Session New
    let sess_res: SessionNewResponse = client
        .session_new(Some("/workspace"), Some("gemini-2.5-pro"))
        .await
        .unwrap();
    assert_eq!(sess_res.session_id, "acp_sess_test123");
    assert_eq!(sess_res.cwd, "/workspace");

    // 3. Tools List
    let tools = client.tools_list().await.unwrap();
    assert_eq!(tools.len(), 1);
    assert_eq!(tools[0].name, "run_command");
    assert_eq!(tools[0].risk_class.as_deref(), Some("R2"));

    // 4. Session Prompt
    let prompt_res: SessionPromptResponse = client
        .session_prompt(&sess_res.session_id, "Fix the authentication bug")
        .await
        .unwrap();
    assert_eq!(prompt_res.session_id, sess_res.session_id);
    assert_eq!(prompt_res.text_content(), "Code refactored successfully.");
    assert!(prompt_res.is_completed());

    // 5. Session Cancel
    let cancel_res = client.session_cancel(&sess_res.session_id).await.unwrap();
    assert!(cancel_res.cancelled);
}

#[tokio::test]
async fn test_legacy_initialize_response_remains_supported() {
    let (client_read, mut server_write) = tokio::io::duplex(8192);
    let (server_read, client_write) = tokio::io::duplex(8192);
    let client = AcpClient::from_streams(client_read, client_write);

    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let line = lines.next_line().await.unwrap().unwrap();
        let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();
        assert_eq!(
            req.params.as_ref().unwrap()["hexContractVersion"],
            HEX_CONTRACT_VERSION
        );
        let resp = serde_json::json!({
            "jsonrpc": "2.0",
            "id": req.id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "session": {"streaming": true, "cancel": true, "history": true},
                    "tools": {"listChanged": false}
                },
                "serverInfo": {"name": "legacy-HEX", "version": "0.1.0"}
            }
        });
        server_write
            .write_all(format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes())
            .await
            .unwrap();
    });

    let response = client.initialize(None).await.unwrap();
    assert_eq!(response.server_info.name, "legacy-HEX");
    assert_eq!(response.protocol_dialect, None);
    assert_eq!(response.hex_contract_version, None);
    assert!(!response.supports_settings_read());
    assert!(!client.supports_feature(HEX_FEATURE_SETTINGS_WRITE).await);
}

#[tokio::test]
async fn test_config_revision_roundtrip_conflict_and_legacy_write() {
    let (client_read, mut server_write) = tokio::io::duplex(16384);
    let (server_read, client_write) = tokio::io::duplex(16384);
    let client = AcpClient::from_streams(client_read, client_write);

    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let mut revision = "sha256:loaded";
        for _ in 0..4 {
            let line = lines.next_line().await.unwrap().unwrap();
            let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();
            let response = match req.method.as_str() {
                "config/get" => serde_json::json!({
                    "jsonrpc": "2.0",
                    "id": req.id,
                    "result": {
                        "path": "/ws/config.yaml",
                        "workspace": "/ws",
                        "dataDir": "/ws/.hex/data",
                        "config": {"runtime": {"maxTurns": 24}},
                        "options": {},
                        "schema": {
                            "version": 1,
                            "fields": {
                                "runtime.maxTurns": {"kind": "int", "min": 1, "max": 1000}
                            }
                        },
                        "revision": "sha256:loaded"
                    }
                }),
                "config/set" => {
                    let expected = req.params.as_ref().unwrap()["expectedRevision"].as_str();
                    if expected == Some(revision) || expected.is_none() {
                        revision = "sha256:saved";
                        serde_json::json!({
                            "jsonrpc": "2.0",
                            "id": req.id,
                            "result": {
                                "path": "/ws/config.yaml",
                                "workspace": "/ws",
                                "dataDir": "/ws/.hex/data",
                                "config": {"runtime": {"maxTurns": 48}},
                                "options": {},
                                "revision": "sha256:saved",
                                "changed": ["runtime.maxTurns"]
                            }
                        })
                    } else {
                        serde_json::json!({
                            "jsonrpc": "2.0",
                            "id": req.id,
                            "error": {
                                "code": JSONRPC_CONFIG_REVISION_CONFLICT,
                                "message": "Config changed since it was loaded",
                                "data": {"actualRevision": "sha256:external"}
                            }
                        })
                    }
                }
                other => panic!("unexpected method {other}"),
            };
            server_write
                .write_all(format!("{response}\n").as_bytes())
                .await
                .unwrap();
        }
    });

    let loaded = client.config_get().await.unwrap();
    assert_eq!(loaded.revision.as_deref(), Some("sha256:loaded"));
    assert_eq!(loaded.schema.unwrap().version, 1);
    let saved = client
        .config_set(
            serde_json::json!({"runtime": {"maxTurns": 48}}),
            Some("sha256:loaded"),
        )
        .await
        .unwrap();
    assert_eq!(saved.revision.as_deref(), Some("sha256:saved"));
    assert_eq!(saved.changed, ["runtime.maxTurns"]);

    let conflict = client
        .config_set(
            serde_json::json!({"runtime": {"maxTurns": 72}}),
            Some("sha256:loaded"),
        )
        .await
        .unwrap_err();
    assert!(conflict.is_config_revision_conflict());
    assert_eq!(
        conflict.config_revision_conflict_revision(),
        Some("sha256:external")
    );

    client
        .config_set(serde_json::json!({"runtime": {"maxTurns": 72}}), None)
        .await
        .unwrap();
}

#[tokio::test]
async fn test_provider_credentials_roundtrip_never_returns_secret_values() {
    let (client_read, mut server_write) = tokio::io::duplex(16384);
    let (server_read, client_write) = tokio::io::duplex(16384);
    let client = AcpClient::from_streams(client_read, client_write);

    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let mut configured = false;
        for _ in 0..3 {
            let line = lines.next_line().await.unwrap().unwrap();
            let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();
            let result = match req.method.as_str() {
                "providers/list" => {
                    serde_json::json!({
                        "storage": {"path": "/ws/credentials.env", "scope": "config_dir"},
                        "providers": [{
                            "id": "anthropic",
                            "name": "Anthropic",
                            "category": "featured",
                            "requiresApiKey": true,
                            "credentialEnvVar": "ANTHROPIC_API_KEY",
                            "credentialConfigured": configured,
                            "credentialSource": if configured { "environment" } else { "none" },
                            "credentialWritable": true,
                            "baseUrlEnvVar": "ANTHROPIC_BASE_URL",
                            "defaultBaseUrl": "https://api.anthropic.com/v1",
                            "signupUrl": "https://console.anthropic.com/settings/keys",
                            "description": "Claude API"
                        }]
                    })
                }
                "providers/credentials/set" => {
                    assert_eq!(req.params.as_ref().unwrap()["provider"], "anthropic");
                    assert_eq!(req.params.as_ref().unwrap()["credential"], "sk-test-only");
                    configured = true;
                    serde_json::json!({
                        "provider": {
                            "id": "anthropic",
                            "name": "Anthropic",
                            "category": "featured",
                            "requiresApiKey": true,
                            "credentialEnvVar": "ANTHROPIC_API_KEY",
                            "credentialConfigured": true,
                            "credentialSource": "environment",
                            "credentialWritable": true,
                            "baseUrlEnvVar": "ANTHROPIC_BASE_URL",
                            "defaultBaseUrl": "https://api.anthropic.com/v1",
                            "signupUrl": null,
                            "description": "Claude API"
                        },
                        "changed": true
                    })
                }
                "providers/credentials/delete" => {
                    assert_eq!(req.params.as_ref().unwrap()["provider"], "anthropic");
                    assert!(req.params.as_ref().unwrap().get("credential").is_none());
                    configured = false;
                    serde_json::json!({
                        "provider": {
                            "id": "anthropic",
                            "name": "Anthropic",
                            "category": "featured",
                            "requiresApiKey": true,
                            "credentialEnvVar": "ANTHROPIC_API_KEY",
                            "credentialConfigured": false,
                            "credentialSource": "none",
                            "credentialWritable": true,
                            "baseUrlEnvVar": "ANTHROPIC_BASE_URL",
                            "defaultBaseUrl": "https://api.anthropic.com/v1",
                            "signupUrl": null,
                            "description": "Claude API"
                        },
                        "changed": true
                    })
                }
                other => panic!("unexpected method {other}"),
            };
            let response = serde_json::json!({"jsonrpc": "2.0", "id": req.id, "result": result});
            assert!(!response.to_string().contains("sk-test-only"));
            server_write
                .write_all(format!("{response}\n").as_bytes())
                .await
                .unwrap();
        }
    });

    let listed = client.providers_list().await.unwrap();
    assert_eq!(listed.storage.scope, "config_dir");
    assert_eq!(
        listed.providers[0].credential_source,
        ProviderCredentialSource::None
    );
    assert!(!listed.providers[0].credential_configured);

    let saved = client
        .set_provider_credential("anthropic", "sk-test-only")
        .await
        .unwrap();
    assert!(saved.changed);
    assert!(saved.provider.credential_configured);
    assert_eq!(
        saved.provider.credential_source,
        ProviderCredentialSource::Environment
    );

    let deleted = client
        .delete_provider_credential("anthropic")
        .await
        .unwrap();
    assert!(deleted.changed);
    assert!(!deleted.provider.credential_configured);
}

#[tokio::test]
async fn test_initialize_rejects_a_newer_server_contract() {
    let (client_read, mut server_write) = tokio::io::duplex(8192);
    let (server_read, client_write) = tokio::io::duplex(8192);
    let client = AcpClient::from_streams(client_read, client_write);

    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let line = lines.next_line().await.unwrap().unwrap();
        let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();
        let resp = serde_json::json!({
            "jsonrpc": "2.0",
            "id": req.id,
            "result": {
                "protocolVersion": "2024-11-05",
                "hexContractVersion": HEX_CONTRACT_VERSION + 1,
                "capabilities": {
                    "session": {"streaming": true, "cancel": true, "history": true},
                    "tools": {"listChanged": false},
                    "features": []
                },
                "serverInfo": {"name": "future-HEX", "version": "99.0.0"}
            }
        });
        server_write
            .write_all(format!("{}\n", serde_json::to_string(&resp).unwrap()).as_bytes())
            .await
            .unwrap();
    });

    let error = client.initialize(None).await.unwrap_err();
    assert!(matches!(error, hex_protocol::AcpError::InvalidResponse(_)));
    assert!(client.negotiated_contract().await.is_none());
}

#[tokio::test]
async fn test_concurrent_request_multiplexing() {
    let (client_read, mut server_write) = tokio::io::duplex(16384);
    let (server_read, client_write) = tokio::io::duplex(16384);

    let client = AcpClient::from_streams(client_read, client_write);

    // Spawn server that responds in reverse order or arbitrary order
    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let mut pending = Vec::new();

        // Read 10 requests
        for _ in 0..10 {
            if let Ok(Some(line)) = lines.next_line().await {
                let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();
                pending.push(req);
            }
        }

        // Send responses in reverse order
        pending.reverse();
        for req in pending {
            let resp = serde_json::json!({
                "jsonrpc": "2.0",
                "id": req.id,
                "result": {
                    "echo_method": req.method,
                    "echo_id": req.id
                }
            });
            let resp_str = serde_json::to_string(&resp).unwrap() + "\n";
            server_write.write_all(resp_str.as_bytes()).await.unwrap();
        }
    });

    // Launch 10 concurrent requests
    let mut handles = Vec::new();
    for i in 0..10 {
        let client_clone = client.clone();
        handles.push(tokio::spawn(async move {
            let method = format!("test_method_{}", i);
            let res: serde_json::Value = client_clone
                .send_request(&method, serde_json::json!({"req_idx": i}))
                .await
                .unwrap();
            assert_eq!(res["echo_method"], method);
        }));
    }

    for h in handles {
        h.await.unwrap();
    }
}

#[test]
fn test_complex_diff_parsing_and_side_by_side() {
    let raw_diff = r#"diff --git a/crates/hex-protocol/Cargo.toml b/crates/hex-protocol/Cargo.toml
index 1111111..2222222 100644
--- a/crates/hex-protocol/Cargo.toml
+++ b/crates/hex-protocol/Cargo.toml
@@ -5,3 +5,4 @@ edition = "2021"
 [dependencies]
 serde = "1.0"
+tokio = "1.0"
diff --git a/notes.txt b/notes.txt
deleted file mode 100644
--- a/notes.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-line 1
-line 2
"#;

    let diff = UnifiedDiff::parse(raw_diff);
    assert_eq!(diff.files.len(), 2);

    // File 1
    let f1 = &diff.files[0];
    assert_eq!(f1.path(), "crates/hex-protocol/Cargo.toml");
    assert_eq!(f1.total_additions(), 1);
    assert_eq!(f1.total_deletions(), 0);

    // File 2 (deleted)
    let f2 = &diff.files[1];
    assert_eq!(f2.path(), "notes.txt");
    assert!(f2.is_deleted);
    assert_eq!(f2.total_deletions(), 2);

    // Side by side row check
    let rows = diff.side_by_side(1);
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[0].left_content.as_deref(), Some("line 1"));
    assert_eq!(rows[0].left_type, Some(DiffLineType::Deleted));
    assert_eq!(rows[0].right_content, None);
}

#[tokio::test]
async fn test_session_subagents_wire_contract() {
    let (client_read, mut server_write) = tokio::io::duplex(16384);
    let (server_read, client_write) = tokio::io::duplex(16384);
    let client = AcpClient::from_streams(client_read, client_write);

    // Exactly the shape harness_core.client.acp._subagent_wire emits.
    let payload = serde_json::json!({
        "sessionId": "ses_1",
        "subagents": [
            {
                "subagentId": "sub_1",
                "parentTaskId": "tsk_1",
                "role": "researcher",
                "goal": "Map the approval flow.",
                "depth": 1,
                "status": "running",
                "startedAt": 1000.0,
                "endedAt": null,
                "interrupted": false,
                "toolCallsCount": 7
            },
            {
                "subagentId": "sub_2",
                "parentTaskId": "tsk_1",
                "role": "test-verifier",
                "goal": "Verify the ordering assertions.",
                "depth": 2,
                "status": "completed",
                "startedAt": 1000.0,
                "endedAt": 1042.0,
                "interrupted": false,
                "toolCallsCount": 3,
                "result": {
                    "status": "completed",
                    "summary": "All ordering assertions hold.",
                    "findings": ["paths sort case-sensitively"],
                    "diffSummary": "1 file changed",
                    "artifacts": ["report.md"],
                    "durationSeconds": 42.0,
                    "error": null
                }
            }
        ]
    });

    tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        let line = lines.next_line().await.unwrap().unwrap();
        let req: JsonRpcRequest = serde_json::from_str(&line).unwrap();
        assert_eq!(req.method, "session/subagents");
        let params = req.params.unwrap();
        assert_eq!(params["sessionId"], "ses_1");
        let resp = serde_json::json!({"jsonrpc": "2.0", "id": req.id, "result": payload});
        let text = serde_json::to_string(&resp).unwrap() + "\n";
        server_write.write_all(text.as_bytes()).await.unwrap();
    });

    let agents = client.session_subagents("ses_1").await.unwrap();
    assert_eq!(agents.len(), 2);

    assert!(agents[0].is_running());
    assert!(agents[0].result.is_none());
    assert_eq!(agents[0].tool_calls_count, 7);
    assert_eq!(agents[0].elapsed_seconds(1042.0), 42);

    assert!(!agents[1].is_running());
    assert_eq!(agents[1].depth, 2);
    assert_eq!(agents[1].elapsed_seconds(9999.0), 42);
    let result = agents[1].result.as_ref().unwrap();
    assert_eq!(result.summary, "All ordering assertions hold.");
    assert_eq!(result.findings, vec!["paths sort case-sensitively"]);
    assert_eq!(result.diff_summary, "1 file changed");
    assert_eq!(result.artifacts, vec!["report.md"]);
    assert_eq!(result.duration_seconds, 42.0);
    assert!(result.error.is_none());
}

#[test]
fn test_session_command_model_metadata_roundtrip() {
    let payload = serde_json::json!({
        "sessionId": "s1",
        "command": "/model",
        "output": "Display text is not the model identity",
        "isError": false,
        "model": "canonical-model-y",
        "provider": "fake-provider"
    });
    let response: hex_protocol::models::SessionCommandResponse =
        serde_json::from_value(payload.clone()).unwrap();
    assert_eq!(response.model.as_deref(), Some("canonical-model-y"));
    assert_eq!(response.provider.as_deref(), Some("fake-provider"));
    assert_eq!(response.is_error, Some(false));
    assert_eq!(serde_json::to_value(response).unwrap(), payload);
}

#[test]
fn test_session_command_metadata_is_optional() {
    for payload in [
        serde_json::json!({
            "sessionId": "s1", "command": "/status", "output": "Ready"
        }),
        serde_json::json!({
            "sessionId": "s1", "command": "/status", "output": "Ready", "isError": false
        }),
        serde_json::json!({
            "sessionId": "s1", "command": "/model", "output": "Rejected", "isError": true
        }),
    ] {
        let response: hex_protocol::models::SessionCommandResponse =
            serde_json::from_value(payload.clone()).unwrap();
        assert!(response.model.is_none());
        assert!(response.provider.is_none());
        assert_eq!(serde_json::to_value(response).unwrap(), payload);
    }
}

#[tokio::test]
async fn test_session_load_task_paged_wire_contract() {
    let (client_read, mut server_write) = tokio::io::duplex(8192);
    let (server_read, client_write) = tokio::io::duplex(8192);
    let client = AcpClient::from_streams(client_read, client_write);
    let payload = serde_json::json!({
        "sessionId": "saved_session", "cwd": "/saved/workspace", "model": "saved-model",
        "pendingApprovalsWithdrawn": 1, "historyCount": 40, "nextBefore": 8,
        "history": [{"task_id": "ledger_task", "prompt": "resume", "response": "prefix",
            "status": "completed", "turnIndex": 8, "promptChars": 6, "responseChars": 9000}]
    });
    let expected = payload.clone();
    let server = tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();
        for params in [
            serde_json::json!({"taskId": "ledger_task", "paged": true}),
            serde_json::json!({"sessionId": "saved_session", "paged": true}),
        ] {
            let line = lines.next_line().await.unwrap().unwrap();
            let request: JsonRpcRequest = serde_json::from_str(&line).unwrap();
            assert_eq!(request.method, "session/load");
            assert_eq!(request.params, Some(params));
            let response =
                serde_json::json!({"jsonrpc": "2.0", "id": request.id, "result": payload});
            server_write
                .write_all((response.to_string() + "\n").as_bytes())
                .await
                .unwrap();
        }
    });
    let loaded = client.session_load_task_paged("ledger_task").await.unwrap();
    assert_eq!(loaded.session_id, "saved_session");
    assert_eq!(loaded.cwd, expected["cwd"].as_str().unwrap());
    assert_eq!(loaded.model, "saved-model");
    assert_eq!(loaded.page.history_count, 40);
    assert_eq!(loaded.page.next_before, Some(8));
    assert_eq!(
        loaded.page.history[0].turn.task_id.as_deref(),
        Some("ledger_task")
    );
    assert_eq!(loaded.page.history[0].turn_index, 8);
    assert_eq!(loaded.page.history[0].response_chars, 9000);
    assert_eq!(
        client.session_load_paged("saved_session").await.unwrap(),
        loaded
    );
    server.await.unwrap();
}

#[test]
fn test_session_prompt_paging_metadata_roundtrip() {
    for turn_index in [0, 3] {
        let payload = serde_json::json!({
            "sessionId": "saved_session", "status": "completed", "taskId": "ledger_task",
            "content": [{"type": "text", "text": "preview"}],
            "responseChars": 9000, "turnIndex": turn_index
        });
        let response: SessionPromptResponse = serde_json::from_value(payload.clone()).unwrap();
        assert_eq!(response.response_chars, Some(9000));
        assert_eq!(response.turn_index, Some(turn_index));
        assert_eq!(response.text_content(), "preview");
        assert_eq!(serde_json::to_value(response).unwrap(), payload);
    }
}

#[test]
fn test_session_prompt_paging_metadata_is_optional() {
    for status in ["completed", "cancelled"] {
        let legacy = serde_json::json!({
            "sessionId": "saved_session", "status": status, "taskId": "ledger_task",
            "content": [{"type": "text", "text": "short final"}]
        });
        for explicit_null in [false, true] {
            let mut payload = legacy.clone();
            if explicit_null {
                payload["responseChars"] = serde_json::Value::Null;
                payload["turnIndex"] = serde_json::Value::Null;
            }
            let response: SessionPromptResponse = serde_json::from_value(payload).unwrap();
            assert_eq!(response.response_chars, None);
            assert_eq!(response.turn_index, None);
            assert_eq!(serde_json::to_value(response).unwrap(), legacy);
        }
    }
}

#[test]
fn test_session_prompt_paging_metadata_rejects_invalid_ordinals() {
    for field in ["responseChars", "turnIndex"] {
        for value in [
            serde_json::json!(-1),
            serde_json::json!(true),
            serde_json::json!("3"),
            serde_json::json!(1.5),
        ] {
            let mut payload = serde_json::json!({
                "sessionId": "saved_session", "status": "completed", "content": []
            });
            payload[field] = value;
            assert!(serde_json::from_value::<SessionPromptResponse>(payload).is_err());
        }
    }
}

#[test]
fn test_subagent_record_tolerates_missing_optional_fields() {
    // list_active_subagents omits the result block entirely.
    let raw = r#"{"sessionId":"s","subagents":[{"subagentId":"sub_9"}]}"#;
    let resp: hex_protocol::models::SessionSubagentsResponse = serde_json::from_str(raw).unwrap();
    let agent = &resp.subagents[0];
    assert_eq!(agent.subagent_id, "sub_9");
    assert_eq!(agent.status, "");
    assert!(!agent.is_running());
    assert!(agent.result.is_none());
    assert_eq!(agent.elapsed_seconds(50.0), 0);
}

#[test]
fn test_approval_decision_params_omit_absent_lease_ttl() {
    let params = hex_protocol::models::ApprovalDecisionParams {
        approval_id: "appr_1".into(),
        decision: "approve_scope".into(),
        reason: None,
        lease_ttl_seconds: None,
    };
    let json = serde_json::to_value(&params).unwrap();
    assert_eq!(json["approvalId"], "appr_1");
    assert_eq!(json["decision"], "approve_scope");
    assert!(json.get("reason").is_none());
    assert!(json.get("leaseTtlSeconds").is_none());

    let with_ttl = hex_protocol::models::ApprovalDecisionParams {
        lease_ttl_seconds: Some(900),
        ..params
    };
    let json = serde_json::to_value(&with_ttl).unwrap();
    assert_eq!(json["leaseTtlSeconds"], 900);
}

#[test]
fn test_approval_decision_response_typed_outcome_and_legacy_shape() {
    let raw = r#"{"approvalId":"appr_1","status":"applied","decision":"approve_scope",
        "applied":true,"outcome":"APPROVE","leaseId":"lease_9","leaseTtlSeconds":900}"#;
    let resp: hex_protocol::models::ApprovalDecisionResponse = serde_json::from_str(raw).unwrap();
    assert_eq!(resp.applied, Some(true));
    assert_eq!(resp.outcome.as_deref(), Some("APPROVE"));
    assert_eq!(resp.lease_id.as_deref(), Some("lease_9"));
    assert_eq!(resp.lease_ttl_seconds, Some(900));

    // Older servers omit the typed fields; deserialization must still succeed.
    let legacy = r#"{"approvalId":"appr_2","status":"acknowledged","decision":"approve"}"#;
    let resp: hex_protocol::models::ApprovalDecisionResponse =
        serde_json::from_str(legacy).unwrap();
    assert_eq!(resp.status, "acknowledged");
    assert_eq!(resp.applied, None);
    assert_eq!(resp.outcome, None);
    assert_eq!(resp.lease_id, None);
    assert_eq!(resp.lease_ttl_seconds, None);
}

#[test]
fn test_session_mode_prompt_and_command_roundtrip() {
    use hex_protocol::models::{SessionCommandResponse, SessionMode, SessionPromptParams};

    assert_eq!(SessionMode::parse("PLAN"), Some(SessionMode::Plan));
    assert_eq!(SessionMode::parse("ask"), Some(SessionMode::Plan));
    assert_eq!(SessionMode::Plan.next(), SessionMode::Agent);
    assert_eq!(SessionMode::Agent.next(), SessionMode::Code);
    assert_eq!(SessionMode::Code.next(), SessionMode::Plan);

    let prompt =
        SessionPromptParams::new_text("ses_1", "Plan this change").with_mode(SessionMode::Plan);
    let prompt_json = serde_json::to_value(&prompt).unwrap();
    assert_eq!(prompt_json["mode"], "plan");
    let decoded_prompt: SessionPromptParams = serde_json::from_value(prompt_json).unwrap();
    assert_eq!(decoded_prompt.mode, Some(SessionMode::Plan));

    let cmd_raw = serde_json::json!({
        "sessionId": "ses_1",
        "command": "/mode",
        "output": "Switched to plan mode",
        "isError": false,
        "mode": "plan"
    });
    let cmd: SessionCommandResponse = serde_json::from_value(cmd_raw.clone()).unwrap();
    assert_eq!(cmd.mode, Some(SessionMode::Plan));
    assert_eq!(serde_json::to_value(cmd).unwrap(), cmd_raw);
}

#[test]
fn test_session_update_planning_and_clarify_roundtrip() {
    use hex_protocol::models::{
        ClarifyRequestNotification, ClarifyResponseParams, ClarifyResponseResult, PlanArtifact,
        SessionMode, SessionUpdateNotification, TodoItem, TodoStatus,
    };

    let raw_update = serde_json::json!({
        "sessionId": "ses_1",
        "updateType": "todo",
        "mode": "plan",
        "todos": [
            {"id": "1", "task": "Inspect protocol", "status": "in_progress"},
            {"id": "2", "content": "Write tests", "status": "pending", "parent": "1"}
        ],
        "plan": {
            "path": ".hex/plans/2026-11-29-plan.md",
            "title": "Plan Mode",
            "markdown": "# Plan"
        }
    });
    let update: SessionUpdateNotification = serde_json::from_value(raw_update).unwrap();
    assert_eq!(update.mode, Some(SessionMode::Plan));
    assert_eq!(
        update.todos,
        Some(vec![
            TodoItem {
                id: "1".into(),
                content: "Inspect protocol".into(),
                status: TodoStatus::InProgress,
                parent: None,
                updated_at: None,
            },
            TodoItem {
                id: "2".into(),
                content: "Write tests".into(),
                status: TodoStatus::Pending,
                parent: Some("1".into()),
                updated_at: None,
            },
        ])
    );
    assert_eq!(
        update.plan,
        Some(PlanArtifact {
            path: ".hex/plans/2026-11-29-plan.md".into(),
            title: "Plan Mode".into(),
            markdown: Some("# Plan".into()),
        })
    );

    let clarify_req: ClarifyRequestNotification = serde_json::from_value(serde_json::json!({
        "sessionId": "ses_1",
        "clarifyId": "clr_1",
        "question": "Where should plans live?",
        "options": [".hex/plans/", ".hermes/plans/"],
        "context": "Plan storage"
    }))
    .unwrap();
    assert!(clarify_req.allow_freeform);
    assert_eq!(clarify_req.options.len(), 2);

    let clarify_resp = ClarifyResponseParams {
        clarify_id: "clr_1".into(),
        session_id: Some("ses_1".into()),
        answer: ".hex/plans/".into(),
        selected_option: Some(".hex/plans/".into()),
        skipped: false,
    };
    let wire = serde_json::to_value(&clarify_resp).unwrap();
    assert_eq!(wire["clarifyId"], "clr_1");
    assert!(wire.get("skipped").is_none());

    let result: ClarifyResponseResult = serde_json::from_value(serde_json::json!({
        "clarifyId": "clr_1",
        "status": "applied",
        "applied": true
    }))
    .unwrap();
    assert_eq!(result.applied, Some(true));
}

#[tokio::test]
async fn test_client_session_set_mode_and_clarify_response_rpc() {
    use hex_protocol::models::{ClarifyResponseParams, SessionMode};

    let (client_read, mut server_write) = tokio::io::duplex(8192);
    let (server_read, client_write) = tokio::io::duplex(8192);
    let client = AcpClient::from_streams(client_read, client_write);

    let server = tokio::spawn(async move {
        let mut lines = BufReader::new(server_read).lines();

        let line1 = lines.next_line().await.unwrap().unwrap();
        let req1: JsonRpcRequest = serde_json::from_str(&line1).unwrap();
        assert_eq!(req1.method, "session/command");
        assert_eq!(
            req1.params,
            Some(serde_json::json!({
                "sessionId": "ses_1",
                "command": "/mode",
                "args": "plan"
            }))
        );
        let resp1 = serde_json::json!({
            "jsonrpc": "2.0",
            "id": req1.id,
            "result": {
                "sessionId": "ses_1",
                "command": "/mode",
                "output": "Active mode switched to: plan",
                "isError": false,
                "mode": "plan"
            }
        });
        server_write
            .write_all((resp1.to_string() + "\n").as_bytes())
            .await
            .unwrap();

        let line2 = lines.next_line().await.unwrap().unwrap();
        let req2: JsonRpcRequest = serde_json::from_str(&line2).unwrap();
        assert_eq!(req2.method, "session/clarifyResponse");
        let resp2 = serde_json::json!({
            "jsonrpc": "2.0",
            "id": req2.id,
            "result": {
                "clarifyId": "clr_1",
                "status": "applied",
                "applied": true
            }
        });
        server_write
            .write_all((resp2.to_string() + "\n").as_bytes())
            .await
            .unwrap();
    });

    let mode_res = client
        .session_set_mode("ses_1", SessionMode::Plan)
        .await
        .unwrap();
    assert_eq!(mode_res.mode, Some(SessionMode::Plan));

    let clarify_res = client
        .session_clarify_response(ClarifyResponseParams {
            clarify_id: "clr_1".into(),
            session_id: Some("ses_1".into()),
            answer: ".hex/plans/".into(),
            selected_option: Some(".hex/plans/".into()),
            skipped: false,
        })
        .await
        .unwrap();
    assert_eq!(clarify_res.applied, Some(true));
    server.await.unwrap();
}
