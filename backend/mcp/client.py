import sys
import subprocess
import json
import logging
import os
import select
import threading
import atexit

logger = logging.getLogger("mcp_client")

class SplunkMCPClient:
    def __init__(self, server_path=None):
        if server_path is None:
            # Default to mock_splunk.py in the same parent directory structure
            base_dir = os.path.dirname(os.path.abspath(__file__))
            server_path = os.path.join(base_dir, "mock_splunk.py")
            
        logger.info(f"Starting Splunk MCP Server subprocess: {server_path}")
        self.process = subprocess.Popen(
            [sys.executable, server_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1
        )
        self.request_id = 1
        self._lock = threading.Lock()
        atexit.register(self.close)
        
        # Start server initialization
        try:
            init_res = self.send_request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "auto-sre-agent-client", "version": "1.0.0"}
            })
            logger.info(f"Splunk MCP Server initialized. Info: {init_res}")
        except Exception as e:
            logger.error(f"Handshake failed: {e}")
            raise e

    def send_request(self, method, params, timeout: float = 15.0):
        with self._lock:
            if not self.process or self.process.poll() is not None:
                raise RuntimeError("MCP Server process is not running.")

            curr_id = self.request_id
            req = {
                "jsonrpc": "2.0",
                "id": curr_id,
                "method": method,
                "params": params
            }
            self.request_id += 1

            # Write JSON request line
            logger.debug(f"Sending JSON-RPC Request: {req}")
            self.process.stdin.write(json.dumps(req) + "\n")
            self.process.stdin.flush()

            # Wait for response with timeout to avoid hanging indefinitely
            ready, _, _ = select.select([self.process.stdout], [], [], timeout)
            if not ready:
                raise TimeoutError(f"MCP Server timed out after {timeout}s waiting for '{method}' response.")

            # Read JSON response line
            line = self.process.stdout.readline()
            if not line:
                stderr_log = self.process.stderr.read() if self.process.stderr else ""
                raise RuntimeError(f"MCP Server terminated unexpectedly. Stderr: {stderr_log}")

            resp = json.loads(line)
            logger.debug(f"Received JSON-RPC Response: {resp}")

            if resp.get("id") != curr_id:
                raise RuntimeError(f"Mismatched JSON-RPC response id: expected {curr_id}, got {resp.get('id')}")

            if "error" in resp:
                err = resp["error"]
                raise RuntimeError(f"MCP Error [{err.get('code')}]: {err.get('message')}")

            return resp.get("result")

    def list_tools(self):
        """Fetch available tools from the MCP server"""
        result = self.send_request("tools/list", {})
        return result.get("tools", [])

    def call_tool(self, tool_name, arguments):
        """Invoke a specific tool on the MCP server"""
        result = self.send_request("tools/call", {
            "name": tool_name,
            "arguments": arguments
        })
        content = result.get("content", [])
        if content and content[0].get("type") == "text":
            return json.loads(content[0].get("text"))
        return content

    def close(self):
        if getattr(self, "process", None) is not None:
            proc = self.process
            self.process = None
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
            except Exception as e:
                logger.warning(f"Error closing Splunk MCP Server subprocess: {e}")
            finally:
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except Exception:
                            pass
            logger.info("Splunk MCP Server subprocess closed.")

# Simple sanity test when run directly
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    client = SplunkMCPClient()
    try:
        tools = client.list_tools()
        print(f"Available tools: {[t['name'] for t in tools]}")
        
        # Test generate spl
        spl_res = client.call_tool("generate_spl", {"question": "find slow payment queries"})
        print(f"Generated SPL: {spl_res}")
        
        # Test run query
        query_res = client.call_tool("run_splunk_query", {"query": spl_res["spl"]})
        print(f"Query Results (APM): {len(query_res.get('results', []))} items found")
        
        # Test audit log
        audit_res = client.call_tool("log_audit_action", {
            "agent_name": "TestAgent",
            "action": "Triggered manual diagnostics test",
            "status": "success",
            "tokens_used": 150
        })
        print(f"Audit log status: {audit_res}")
    finally:
        client.close()
