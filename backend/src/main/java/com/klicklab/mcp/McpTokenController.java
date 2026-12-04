package com.klicklab.mcp;

import com.klicklab.auth.AuthUser;
import com.klicklab.mcp.McpTokenRepository.McpTokenRow;
import com.klicklab.mcp.McpTokenService.IssuedToken;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.time.OffsetDateTime;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** MCP 서버용 장기 토큰 관리. 항상 로그인한 사용자 본인의 토큰만 다룬다. */
@RestController
@RequestMapping("/api/mcp/tokens")
public class McpTokenController {

    public record CreateRequest(String name, Integer expiresInDays) {
    }

    private final McpTokenService service;

    public McpTokenController(McpTokenService service) {
        this.service = service;
    }

    @PostMapping
    public ResponseEntity<Map<String, Object>> create(@AuthenticationPrincipal AuthUser user,
                                                      @RequestBody CreateRequest body) {
        IssuedToken issued = service.issue(user, body.name(), body.expiresInDays());
        McpTokenRow row = issued.row();
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("id", row.id());
        out.put("name", row.name());
        out.put("token", issued.token());
        out.put("tokenPrefix", row.tokenPrefix());
        out.put("scope", row.scope());
        out.put("expiresAt", row.expiresAt());
        out.put("createdAt", row.createdAt());
        return ResponseEntity.status(HttpStatus.CREATED).body(out);
    }

    @GetMapping
    public List<Map<String, Object>> list(@AuthenticationPrincipal AuthUser user) {
        return service.list(user).stream().map(McpTokenController::summary).toList();
    }

    @DeleteMapping("/{id}")
    public ResponseEntity<Void> revoke(@AuthenticationPrincipal AuthUser user, @PathVariable long id) {
        service.revoke(user, id);
        return ResponseEntity.noContent().build();
    }

    private static Map<String, Object> summary(McpTokenRow row) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("id", row.id());
        out.put("name", row.name());
        out.put("tokenPrefix", row.tokenPrefix());
        out.put("scope", row.scope());
        out.put("expiresAt", row.expiresAt());
        out.put("lastUsedAt", row.lastUsedAt());
        out.put("createdAt", row.createdAt());
        out.put("revokedAt", row.revokedAt());
        return out;
    }
}
