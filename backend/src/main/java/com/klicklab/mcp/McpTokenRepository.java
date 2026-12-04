package com.klicklab.mcp;

import com.klicklab.common.Db;
import org.springframework.jdbc.core.namedparam.NamedParameterJdbcTemplate;
import org.springframework.stereotype.Repository;

import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.OffsetDateTime;
import java.util.List;

@Repository
public class McpTokenRepository {

    /** 토큰 해시와 원문은 담지 않는다 (응답에 노출되지 않게). */
    public record McpTokenRow(long id, String name, String tokenPrefix, String scope, OffsetDateTime expiresAt,
                              OffsetDateTime lastUsedAt, OffsetDateTime createdAt, OffsetDateTime revokedAt) {
    }

    private final NamedParameterJdbcTemplate jdbc;

    public McpTokenRepository(NamedParameterJdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    /** 사용자 행을 잠가 같은 사용자의 동시 발급을 직렬화한다 (활성 토큰 수 제한이 깨지지 않게). */
    public void lockUser(String userId) {
        jdbc.query("SELECT id FROM users WHERE id = :userId::uuid FOR UPDATE",
                Db.params("userId", userId), rs -> {
                });
    }

    public int countActive(String userId, OffsetDateTime now) {
        Integer count = jdbc.queryForObject("""
                SELECT count(*) FROM mcp_tokens
                WHERE user_id = :userId::uuid AND revoked_at IS NULL AND expires_at > :now
                """, Db.params("userId", userId, "now", now), Integer.class);
        return count == null ? 0 : count;
    }

    public McpTokenRow insert(String userId, String sdkKey, String name, String tokenHash, String tokenPrefix,
                              String scope, OffsetDateTime expiresAt) {
        return jdbc.queryForObject("""
                        INSERT INTO mcp_tokens (user_id, sdk_key, name, token_hash, token_prefix, scope, expires_at)
                        VALUES (:userId::uuid, :sdkKey, :name, :hash, :prefix, :scope, :expiresAt)
                        RETURNING id, name, token_prefix, scope, expires_at, last_used_at, created_at, revoked_at
                        """,
                Db.params("userId", userId, "sdkKey", sdkKey, "name", name, "hash", tokenHash,
                        "prefix", tokenPrefix, "scope", scope, "expiresAt", expiresAt),
                McpTokenRepository::map);
    }

    public List<McpTokenRow> listByUser(String userId) {
        return jdbc.query("""
                        SELECT id, name, token_prefix, scope, expires_at, last_used_at, created_at, revoked_at
                        FROM mcp_tokens WHERE user_id = :userId::uuid
                        ORDER BY created_at DESC, id DESC
                        """,
                Db.params("userId", userId), McpTokenRepository::map);
    }

    /** @return 폐기한 행 수. 이미 폐기한 토큰은 revoked_at 을 유지하고 1 을 돌려준다(멱등). 내 토큰이 아니면 0 */
    public int revoke(String userId, long id, OffsetDateTime now) {
        return jdbc.update("""
                UPDATE mcp_tokens SET revoked_at = COALESCE(revoked_at, :now)
                WHERE id = :id AND user_id = :userId::uuid
                """, Db.params("userId", userId, "id", id, "now", now));
    }

    private static McpTokenRow map(ResultSet rs, int i) throws SQLException {
        return new McpTokenRow(rs.getLong("id"), rs.getString("name"), rs.getString("token_prefix"),
                rs.getString("scope"), rs.getObject("expires_at", OffsetDateTime.class),
                rs.getObject("last_used_at", OffsetDateTime.class),
                rs.getObject("created_at", OffsetDateTime.class),
                rs.getObject("revoked_at", OffsetDateTime.class));
    }
}
