#![cfg(test)]
//! The real HTTP Controller and Unix-socket helper boundaries, faked at the
//! socket so entry-point tests exercise production request, concurrency and
//! settlement code rather than private combinators.

use super::*;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::Duration;
use vonk_agent_protocol::canonical_generated_json;
use vonk_agent_protocol::generated::{
    HelperErrorCode, HostHelperResponse, HostHelperResponseStatus,
};

pub(in crate::executor) struct FakeHttpRequest {
    pub(in crate::executor) method: String,
    pub(in crate::executor) target: String,
    pub(in crate::executor) headers: Vec<(String, String)>,
    pub(in crate::executor) body: Vec<u8>,
}

impl FakeHttpRequest {
    pub(in crate::executor) fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(key, _)| key.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.as_str())
    }

    pub(in crate::executor) fn path(&self) -> &str {
        self.target
            .split('?')
            .next()
            .unwrap_or(self.target.as_str())
    }
}

pub(in crate::executor) struct FakeHttpReply {
    pub(in crate::executor) status: u16,
    pub(in crate::executor) headers: Vec<(String, String)>,
    pub(in crate::executor) chunks: Vec<Vec<u8>>,
    pub(in crate::executor) chunk_delay: Option<Duration>,
}

impl FakeHttpReply {
    pub(in crate::executor) fn empty(status: u16) -> Self {
        Self {
            status,
            headers: Vec::new(),
            chunks: Vec::new(),
            chunk_delay: None,
        }
    }

    pub(in crate::executor) fn body(status: u16, body: impl Into<Vec<u8>>) -> Self {
        Self {
            status,
            headers: Vec::new(),
            chunks: vec![body.into()],
            chunk_delay: None,
        }
    }

    pub(in crate::executor) fn chunks(status: u16, chunks: Vec<Vec<u8>>, delay: Duration) -> Self {
        Self {
            status,
            headers: Vec::new(),
            chunks,
            chunk_delay: Some(delay),
        }
    }

    pub(in crate::executor) fn from_value(status: u16, value: &Value) -> Self {
        Self::body(status, serde_json::to_vec(value).unwrap())
    }

    pub(in crate::executor) fn header(mut self, name: &str, value: impl Into<String>) -> Self {
        self.headers.push((name.to_owned(), value.into()));
        self
    }
}

pub(in crate::executor) struct FakeHelperCall {
    pub(in crate::executor) body: Value,
    pub(in crate::executor) request_root: PathBuf,
}

impl FakeHelperCall {
    pub(in crate::executor) fn is_grant(&self) -> bool {
        self.body.get("claims").is_some()
    }

    pub(in crate::executor) fn grant_action(&self) -> Option<&str> {
        self.body
            .pointer("/claims/operation/action")
            .and_then(Value::as_str)
    }

    pub(in crate::executor) fn request_id(&self) -> Uuid {
        let value = self
            .body
            .pointer("/claims/request_id")
            .or_else(|| self.body.get("request_id"))
            .expect("helper call carries a request id");
        Uuid::parse_str(value.as_str().expect("request id is a string")).unwrap()
    }

    pub(in crate::executor) fn request_sha256(&self) -> &str {
        self.body
            .pointer("/claims/operation/request_sha256")
            .or_else(|| self.body.get("request_sha256"))
            .and_then(Value::as_str)
            .expect("helper call names its request document")
    }

    pub(in crate::executor) fn request_file(&self) -> PathBuf {
        self.request_root
            .join(format!("{}.json", self.request_sha256()))
    }
}

pub(in crate::executor) fn helper_executed(request_id: Uuid) -> Vec<u8> {
    let response = HostHelperResponse {
        exit_account: None,
        container_labels: None,
        diagnostic: None,
        error_code: None,
        exit_code: Some(0),
        installation_intent_nonce: None,
        job_progress_at: None,
        process_logs: None,
        process_running: None,
        request_id: Some(request_id),
        schema_version: 1,
        status: HostHelperResponseStatus::ContainerRuntimeRequestExecuted,
    };
    canonical_generated_json(&response).unwrap()
}

pub(in crate::executor) fn helper_rejected(request_id: Uuid, code: HelperErrorCode) -> Vec<u8> {
    let response = HostHelperResponse {
        exit_account: None,
        container_labels: None,
        diagnostic: None,
        error_code: Some(code),
        exit_code: None,
        installation_intent_nonce: None,
        job_progress_at: None,
        process_logs: None,
        process_running: None,
        request_id: Some(request_id),
        schema_version: 1,
        status: HostHelperResponseStatus::Rejected,
    };
    canonical_generated_json(&response).unwrap()
}

/// The Controller's signed-grant answer for any host-runtime grant request.
/// The helper treats the grant as authorized; the signature itself is not
/// verified by the agent, its authority suite owns that check.
pub(in crate::executor) fn grant_reply(request: &FakeHttpRequest) -> FakeHttpReply {
    let body: Value = serde_json::from_slice(&request.body).unwrap();
    let request_id = Uuid::new_v4();
    let grant = json!({
        "grant": {
            "claims": {
                "authority": "vonk.host-maintenance-helper",
                "expires_at": 2_100_000_060_i64,
                "issued_at": 2_100_000_000_i64,
                "node_id": NODE_ID,
                "operation": {
                    "action": body["action"].clone(),
                    "fence": body["fence"].clone(),
                    "request_sha256": body["request_sha256"].clone(),
                    "type": "execute-container-runtime-request"
                },
                "request_id": request_id,
                "schema_version": 1
            },
            "schema_version": 1,
            "signature": {
                "algorithm": "ed25519",
                "key_id": "d".repeat(64),
                "value": "e".repeat(128)
            }
        }
    });
    FakeHttpReply::from_value(200, &grant)
}

type HttpHandler = dyn Fn(FakeHttpRequest) -> FakeHttpReply + Send + Sync;
type HelperHandler = dyn Fn(FakeHelperCall) -> Vec<u8> + Send + Sync;

/// A fake Controller and privileged helper serving real sockets.
pub(in crate::executor) struct FakeBoundary {
    pub(in crate::executor) client: AgentHttpClient,
    pub(in crate::executor) helper_socket: PathBuf,
    pub(in crate::executor) runtime_root: tempfile::TempDir,
    stop: Arc<AtomicBool>,
}

impl FakeBoundary {
    pub(in crate::executor) fn new<H, G>(on_http: H, on_helper: G) -> Self
    where
        H: Fn(FakeHttpRequest) -> FakeHttpReply + Send + Sync + 'static,
        G: Fn(FakeHelperCall) -> Vec<u8> + Send + Sync + 'static,
    {
        let runtime_root = tempdir().unwrap();
        let helper_socket = runtime_root.path().join("helper.sock");
        let request_root = runtime_root.path().join("runtime-requests");
        let listener = TcpListener::bind(crate::client::test_support::FIXTURE_BIND).unwrap();
        listener.set_nonblocking(true).unwrap();
        let address = listener.local_addr().unwrap();
        let stop = Arc::new(AtomicBool::new(false));
        let handler: Arc<HttpHandler> = Arc::new(on_http);
        let stopped = Arc::clone(&stop);
        thread::spawn(move || {
            while !stopped.load(Ordering::SeqCst) {
                match listener.accept() {
                    Ok((stream, _)) => {
                        let handler = Arc::clone(&handler);
                        thread::spawn(move || serve_http(stream, handler.as_ref()));
                    }
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(1));
                    }
                    Err(error) => panic!("fake Controller listener: {error}"),
                }
            }
        });
        let helper = UnixListener::bind(&helper_socket).unwrap();
        helper.set_nonblocking(true).unwrap();
        let helper_handler: Arc<HelperHandler> = Arc::new(on_helper);
        let stopped = Arc::clone(&stop);
        thread::spawn(move || {
            while !stopped.load(Ordering::SeqCst) {
                match helper.accept() {
                    Ok((stream, _)) => {
                        let handler = Arc::clone(&helper_handler);
                        let request_root = request_root.clone();
                        thread::spawn(move || {
                            serve_helper(stream, &request_root, handler.as_ref());
                        });
                    }
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(1));
                    }
                    Err(error) => panic!("fake helper listener: {error}"),
                }
            }
        });
        Self {
            client: AgentHttpClient::for_http_test(&format!("http://{address}/"), NODE_ID),
            helper_socket,
            runtime_root,
            stop,
        }
    }
}

impl Drop for FakeBoundary {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
    }
}

type HttpRequestParts = (String, String, Vec<(String, String)>, Vec<u8>);

fn read_request_head(stream: &mut TcpStream) -> Option<HttpRequestParts> {
    let mut request = Vec::new();
    let mut buffer = [0_u8; 4096];
    let header_end = loop {
        let read = stream.read(&mut buffer).ok()?;
        if read == 0 {
            return None;
        }
        request.extend_from_slice(&buffer[..read]);
        if let Some(end) = request.windows(4).position(|part| part == b"\r\n\r\n") {
            break end + 4;
        }
        if request.len() > 64 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&request[..header_end]).into_owned();
    let mut lines = head.split("\r\n");
    let request_line = lines.next()?;
    let mut request_parts = request_line.split(' ');
    let method = request_parts.next()?.to_owned();
    let target = request_parts.next()?.to_owned();
    let mut headers = Vec::new();
    for line in lines {
        if line.is_empty() {
            break;
        }
        if let Some((name, value)) = line.split_once(':') {
            headers.push((name.trim().to_owned(), value.trim().to_owned()));
        }
    }
    let length = headers
        .iter()
        .find_map(|(name, value)| {
            name.eq_ignore_ascii_case("content-length")
                .then(|| value.parse::<usize>().ok())
                .flatten()
        })
        .unwrap_or(0);
    while request.len() < header_end + length {
        let read = stream.read(&mut buffer).ok()?;
        if read == 0 {
            return None;
        }
        request.extend_from_slice(&buffer[..read]);
    }
    Some((
        method,
        target,
        headers,
        request[header_end..header_end + length].to_vec(),
    ))
}

fn serve_http(mut stream: TcpStream, handler: &HttpHandler) {
    if stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .is_err()
    {
        return;
    }
    let Some((method, target, headers, body)) = read_request_head(&mut stream) else {
        return;
    };
    let reply = handler(FakeHttpRequest {
        method,
        target,
        headers,
        body,
    });
    let total: usize = reply.chunks.iter().map(Vec::len).sum();
    let mut head = format!("HTTP/1.1 {} Response\r\n", reply.status);
    for (name, value) in &reply.headers {
        head.push_str(name);
        head.push_str(": ");
        head.push_str(value);
        head.push_str("\r\n");
    }
    head.push_str("Content-Length: ");
    head.push_str(&total.to_string());
    head.push_str("\r\nConnection: close\r\n\r\n");
    if stream.write_all(head.as_bytes()).is_err() {
        return;
    }
    for chunk in reply.chunks {
        if let Some(delay) = reply.chunk_delay {
            thread::sleep(delay);
        }
        if stream.write_all(&chunk).is_err() || stream.flush().is_err() {
            return;
        }
    }
}

fn serve_helper(mut stream: UnixStream, request_root: &Path, handler: &HelperHandler) {
    if stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .is_err()
    {
        return;
    }
    let mut prefix = [0_u8; 4];
    if stream.read_exact(&mut prefix).is_err() {
        return;
    }
    let length = u32::from_be_bytes(prefix) as usize;
    if length == 0 || length > vonk_agent_protocol::MAX_HELPER_FRAME_BYTES {
        return;
    }
    let mut body = vec![0_u8; length];
    if stream.read_exact(&mut body).is_err() {
        return;
    }
    let Ok(value) = serde_json::from_slice::<Value>(&body) else {
        return;
    };
    let response = handler(FakeHelperCall {
        body: value,
        request_root: request_root.to_path_buf(),
    });
    let Ok(length) = u32::try_from(response.len()) else {
        return;
    };
    if stream.write_all(&length.to_be_bytes()).is_err() {
        return;
    }
    if stream.write_all(&response).is_err() {
        // The caller closed its socket before the helper's answer arrived.
    }
}
