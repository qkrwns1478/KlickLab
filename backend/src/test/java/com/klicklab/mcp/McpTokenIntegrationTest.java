package com.klicklab.mcp;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.MvcResult;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.postgresql.PostgreSQLContainer;
import org.testcontainers.utility.DockerImageName;

import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.hamcrest.Matchers.hasSize;
import static org.hamcrest.Matchers.not;
import static org.hamcrest.Matchers.containsString;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.delete;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest(properties = {
        "klicklab.jwt.secret=test-access-secret-0123456789-abcdefghij",
        "klicklab.jwt.refresh-secret=test-refresh-secret-0123456789-abcdefghij",
        "klicklab.auth.auto-approve=true",
        "klicklab.rollup.enabled=false",
        "klicklab.aggregation.enabled=false",
        "spring.config.import=",
})
@AutoConfigureMockMvc
@Testcontainers(disabledWithoutDocker = true)
class McpTokenIntegrationTest {

    @Container
    @ServiceConnection
    static PostgreSQLContainer postgres = new PostgreSQLContainer(
            DockerImageName.parse("pgvector/pgvector:pg17").asCompatibleSubstituteFor("postgres"));

    @Autowired
    MockMvc mvc;
    @Autowired
    JdbcTemplate jdbc;

    @Test
    void issueListAndRevoke() throws Exception {
        String access = newUser();
        MvcResult created = mvc.perform(post("/api/mcp/tokens").header("Authorization", "Bearer " + access)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"name\":\"Claude Code\",\"expiresInDays\":30}"))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.name").value("Claude Code"))
                .andExpect(jsonPath("$.scope").value("mcp:read"))
                .andExpect(jsonPath("$.expiresAt").isNotEmpty())
                .andExpect(jsonPath("$.createdAt").isNotEmpty())
                .andReturn();
        String body = created.getResponse().getContentAsString();
        String token = field(body, "token");
        String prefix = field(body, "tokenPrefix");
        long id = Long.parseLong(field(body, "id"));
        assertTrue(token.matches("klk_[A-Za-z0-9_-]{43}"), "klk_ + 32바이트 base64url(패딩 없음)");
        assertEquals(token.substring(4, 12), prefix);

        // DB 에는 해시만 있고 원문이 없다
        String hash = jdbc.queryForObject("SELECT token_hash FROM mcp_tokens WHERE id = ?", String.class, id);
        assertEquals(McpTokenService.sha256Hex(token), hash);
        assertEquals(0, jdbc.queryForObject(
                "SELECT count(*) FROM mcp_tokens WHERE token_hash = ? OR token_prefix = ?", Integer.class, token, token));

        // 목록에는 원문·해시가 나오지 않는다
        mvc.perform(get("/api/mcp/tokens").header("Authorization", "Bearer " + access))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$", hasSize(1)))
                .andExpect(jsonPath("$[0].id").value(id))
                .andExpect(jsonPath("$[0].tokenPrefix").value(prefix))
                .andExpect(jsonPath("$[0].lastUsedAt").doesNotExist())
                .andExpect(jsonPath("$[0].revokedAt").doesNotExist())
                .andExpect(jsonPath("$[0].token").doesNotExist())
                .andExpect(jsonPath("$[0].tokenHash").doesNotExist())
                .andExpect(content().string(not(containsString(token))))
                .andExpect(content().string(not(containsString(hash))));

        mvc.perform(delete("/api/mcp/tokens/" + id).header("Authorization", "Bearer " + access))
                .andExpect(status().isNoContent());
        // 폐기해도 목록에 남고 revokedAt 이 채워진다 (soft)
        mvc.perform(get("/api/mcp/tokens").header("Authorization", "Bearer " + access))
                .andExpect(jsonPath("$", hasSize(1)))
                .andExpect(jsonPath("$[0].revokedAt").isNotEmpty());
        assertNotNull(jdbc.queryForObject("SELECT revoked_at FROM mcp_tokens WHERE id = ?",
                java.time.OffsetDateTime.class, id));
    }

    @Test
    void listIsNewestFirst() throws Exception {
        String access = newUser();
        issue(access, "first", 7);
        issue(access, "second", 7);
        mvc.perform(get("/api/mcp/tokens").header("Authorization", "Bearer " + access))
                .andExpect(jsonPath("$[0].name").value("second"))
                .andExpect(jsonPath("$[1].name").value("first"));
    }

    @Test
    void limitsActiveTokensToTen() throws Exception {
        String access = newUser();
        long first = 0;
        for (int i = 0; i < 10; i++) {
            long id = Long.parseLong(field(issue(access, "t" + i, 7), "id"));
            if (i == 0) {
                first = id;
            }
        }
        mvc.perform(post("/api/mcp/tokens").header("Authorization", "Bearer " + access)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"name\":\"over\",\"expiresInDays\":7}"))
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.error").isNotEmpty());
        // 폐기하면 다시 만들 수 있다
        mvc.perform(delete("/api/mcp/tokens/" + first).header("Authorization", "Bearer " + access))
                .andExpect(status().isNoContent());
        issue(access, "again", 7);
    }

    @Test
    void cannotRevokeOtherUsersTokenOrUnknownId() throws Exception {
        String owner = newUser();
        String other = newUser();
        long id = Long.parseLong(field(issue(owner, "mine", 7), "id"));

        mvc.perform(delete("/api/mcp/tokens/" + id).header("Authorization", "Bearer " + other))
                .andExpect(status().isNotFound());
        mvc.perform(delete("/api/mcp/tokens/987654321").header("Authorization", "Bearer " + owner))
                .andExpect(status().isNotFound());
        // 다른 사용자의 토큰은 목록에도 보이지 않고, 폐기되지 않았다
        mvc.perform(get("/api/mcp/tokens").header("Authorization", "Bearer " + other))
                .andExpect(jsonPath("$", hasSize(0)));
        assertEquals(0, jdbc.queryForObject(
                "SELECT count(*) FROM mcp_tokens WHERE id = ? AND revoked_at IS NOT NULL", Integer.class, id));
    }

    @Test
    void validatesRequestAndRequiresAuth() throws Exception {
        String access = newUser();
        for (String bad : new String[]{
                "{\"name\":\"\",\"expiresInDays\":7}",
                "{\"name\":\"" + "x".repeat(101) + "\",\"expiresInDays\":7}",
                "{\"name\":\"a\",\"expiresInDays\":8}",
                "{\"name\":\"a\"}"}) {
            mvc.perform(post("/api/mcp/tokens").header("Authorization", "Bearer " + access)
                            .contentType(MediaType.APPLICATION_JSON).content(bad))
                    .andExpect(status().isBadRequest());
        }
        mvc.perform(get("/api/mcp/tokens")).andExpect(status().isUnauthorized());
        mvc.perform(post("/api/mcp/tokens").contentType(MediaType.APPLICATION_JSON)
                .content("{\"name\":\"a\",\"expiresInDays\":7}")).andExpect(status().isUnauthorized());
    }

    private String issue(String access, String name, int days) throws Exception {
        return mvc.perform(post("/api/mcp/tokens").header("Authorization", "Bearer " + access)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"name\":\"" + name + "\",\"expiresInDays\":" + days + "}"))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
    }

    private String newUser() throws Exception {
        String email = "u" + UUID.randomUUID() + "@klicklab.co.kr";
        String creds = "{\"email\":\"" + email + "\",\"password\":\"pw1234\"}";
        mvc.perform(post("/api/auth/register").contentType(MediaType.APPLICATION_JSON).content(creds))
                .andExpect(status().isCreated());
        MvcResult login = mvc.perform(post("/api/auth/login").contentType(MediaType.APPLICATION_JSON).content(creds))
                .andExpect(status().isOk()).andReturn();
        return field(login.getResponse().getContentAsString(), "accessToken");
    }

    private static String field(String json, String name) {
        Matcher m = Pattern.compile("\"" + name + "\":\"?([^\",}]+)\"?").matcher(json);
        assertTrue(m.find(), name + " in " + json);
        return m.group(1);
    }
}
