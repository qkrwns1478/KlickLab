package com.klicklab.mcp;

import com.klicklab.auth.AuthUser;
import com.klicklab.common.AppClock;
import com.klicklab.mcp.McpTokenRepository.McpTokenRow;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.server.ResponseStatusException;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.time.OffsetDateTime;
import java.util.Base64;
import java.util.HexFormat;
import java.util.List;
import java.util.Set;

/** MCP 장기 토큰 발급·목록·폐기. 토큰 원문은 발급 응답에서만 돌려주고 DB 에는 SHA-256 해시만 저장한다. */
@Service
public class McpTokenService {

    static final String PREFIX = "klk_";
    static final String SCOPE = "mcp:read";
    static final int MAX_ACTIVE = 10;
    static final int MAX_NAME_LENGTH = 100;
    static final Set<Integer> EXPIRES_IN_DAYS = Set.of(7, 30, 90, 365);
    private static final int PREFIX_DISPLAY_LENGTH = 8;

    /** token 은 발급 응답에만 채운다. */
    public record IssuedToken(McpTokenRow row, String token) {
    }

    private final McpTokenRepository repository;
    private final AppClock clock;
    private final SecureRandom random = new SecureRandom();

    public McpTokenService(McpTokenRepository repository, AppClock clock) {
        this.repository = repository;
        this.clock = clock;
    }

    @Transactional
    public IssuedToken issue(AuthUser user, String name, Integer expiresInDays) {
        String trimmed = name == null ? "" : name.trim();
        if (trimmed.isEmpty() || trimmed.length() > MAX_NAME_LENGTH) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "토큰 이름은 1~" + MAX_NAME_LENGTH + "자여야 합니다.");
        }
        if (expiresInDays == null || !EXPIRES_IN_DAYS.contains(expiresInDays)) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "만료 기간은 7, 30, 90, 365일 중 하나여야 합니다.");
        }
        OffsetDateTime now = clock.now().toOffsetDateTime();
        repository.lockUser(user.userId());
        if (repository.countActive(user.userId(), now) >= MAX_ACTIVE) {
            throw new ResponseStatusException(HttpStatus.CONFLICT,
                    "활성 토큰은 최대 " + MAX_ACTIVE + "개까지 만들 수 있습니다. 사용하지 않는 토큰을 폐기한 뒤 다시 시도하세요.");
        }
        String token = generateToken();
        McpTokenRow row = repository.insert(user.userId(), user.sdkKey(), trimmed, sha256Hex(token),
                token.substring(PREFIX.length(), PREFIX.length() + PREFIX_DISPLAY_LENGTH), SCOPE,
                now.plusDays(expiresInDays));
        return new IssuedToken(row, token);
    }

    public List<McpTokenRow> list(AuthUser user) {
        return repository.listByUser(user.userId());
    }

    public void revoke(AuthUser user, long id) {
        if (repository.revoke(user.userId(), id, clock.now().toOffsetDateTime()) == 0) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "토큰을 찾을 수 없습니다.");
        }
    }

    /** klk_ + 32바이트 난수의 base64url (패딩 없음) */
    String generateToken() {
        byte[] bytes = new byte[32];
        random.nextBytes(bytes);
        return PREFIX + Base64.getUrlEncoder().withoutPadding().encodeToString(bytes);
    }

    static String sha256Hex(String value) {
        try {
            return HexFormat.of().formatHex(
                    MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }
}
