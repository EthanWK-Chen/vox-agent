CREATE TABLE IF NOT EXISTS call_record (
    id            BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    room_name     VARCHAR(64)  NOT NULL UNIQUE,
    system_prompt TEXT         NOT NULL,
    greeting      VARCHAR(500) NOT NULL,
    created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
) DEFAULT CHARACTER SET utf8mb4;
