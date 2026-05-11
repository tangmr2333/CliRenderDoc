/*
 * rdoc_trigger.c - Headless RenderDoc frame capture trigger for Android.
 *
 * Connects to the RenderDoc target-control abstract Unix domain socket
 * (@renderdoc_<port>) inside the injected app process and sends a
 * TriggerCapture command using the RenderDoc serialisation protocol.
 *
 * IMPORTANT: RenderDoc uses a streaming serialiser with 64-byte chunk
 * alignment. Each chunk is:
 *   [4B LE] chunkID (bottom 16 bits) | flags (top 16 bits)
 *   [4B LE] length = 0 (streaming mode)
 *   [payload bytes...]
 *   [zero-padding to next 64-byte boundary]
 *
 * The server's EndChunk() calls AlignTo<64>(), so both sides must
 * pad/consume to 64-byte boundaries.
 *
 * Build (from NDK):
 *   aarch64-linux-android21-clang -o rdoc_trigger rdoc_trigger.c -static
 *
 * Usage on device:
 *   ./rdoc_trigger [port] [num_frames]
 *   ./rdoc_trigger 38920 1
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <stdint.h>
#include <errno.h>
#include <time.h>

/*
 * Packet types (from renderdoc core/target_control.cpp):
 *   ePacket_Noop            = 1
 *   ePacket_Handshake       = 2
 *   ePacket_Busy            = 3
 *   ePacket_NewCapture      = 4
 *   ePacket_APIUse          = 5
 *   ePacket_TriggerCapture  = 6
 *   ePacket_CopyCapture     = 7
 *   ePacket_DeleteCapture   = 8
 *   ePacket_QueueCapture    = 9
 *   ePacket_NewChild        = 10
 *   ePacket_CaptureProgress = 11
 *
 * TargetControlProtocolVersion = 6 (in RenderDoc 1.14)
 *
 * Handshake payload (client -> server):
 *   uint32  protocolVersion
 *   uint32  clientNameLength
 *   char[]  clientName (no null terminator)
 *   uint8   forceConnection (bool, serialised as uint32 by SERIALISE_ELEMENT)
 *
 * TriggerCapture payload:
 *   uint32  numFrames
 */

#define PACKET_HANDSHAKE       2
#define PACKET_BUSY            3
#define PACKET_NEW_CAPTURE     4
#define PACKET_TRIGGER_CAPTURE 6
#define PROTOCOL_VERSION       6
#define CHUNK_ALIGNMENT        64

static int recv_all(int fd, void *buf, size_t len) {
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, (char*)buf + got, len - got, 0);
        if (n <= 0) return -1;
        got += n;
    }
    return 0;
}

static int send_all(int fd, const void *buf, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, (const char*)buf + sent, len - sent, 0);
        if (n <= 0) return -1;
        sent += n;
    }
    return 0;
}

/*
 * Send a RenderDoc streaming chunk:
 *   [4B chunkID][4B length=0][payload][zero-pad to 64B boundary]
 *
 * Total bytes sent = next multiple of 64 >= (8 + payload_len)
 */
static int send_chunk(int fd, uint32_t chunk_id, const void *payload, uint32_t payload_len) {
    /* Calculate total size with 64-byte alignment */
    uint32_t raw_size = 8 + payload_len;  /* header + payload */
    uint32_t padded_size = (raw_size + CHUNK_ALIGNMENT - 1) & ~(CHUNK_ALIGNMENT - 1);
    uint32_t pad_bytes = padded_size - raw_size;

    /* Build the entire chunk in one buffer */
    uint8_t *buf = calloc(padded_size, 1);  /* calloc zeros = padding */
    if (!buf) return -1;

    /* Header: chunkID with no flags, length=0 (streaming mode) */
    uint32_t header[2];
    header[0] = chunk_id & 0x0000FFFF;  /* ChunkIndexMask = 0x0000FFFF */
    header[1] = 0;                       /* length = 0 for streaming mode */
    memcpy(buf, header, 8);

    /* Payload */
    if (payload_len > 0)
        memcpy(buf + 8, payload, payload_len);

    /* Remaining bytes are already zero (padding) from calloc */

    printf("  [send_chunk] id=%u, payload=%u, padded_total=%u (pad=%u)\n",
           chunk_id, payload_len, padded_size, pad_bytes);

    int ret = send_all(fd, buf, padded_size);
    free(buf);
    return ret;
}

/*
 * Receive a RenderDoc streaming chunk.
 * Reads the 8-byte header, then the payload, then consumes alignment padding.
 * Returns the chunk_id and a malloc'd payload buffer (caller must free).
 * payload_out may be NULL if payload is empty.
 */
static int recv_chunk(int fd, uint32_t *chunk_id, uint8_t **payload_out, uint32_t *payload_len_out) {
    /* Read 8-byte header */
    uint32_t header[2];
    if (recv_all(fd, header, 8) < 0) return -1;

    *chunk_id = header[0] & 0x0000FFFF;
    uint32_t length_field = header[1];  /* 0 in streaming mode */

    printf("  [recv_chunk] header: id=%u, length_field=%u\n", *chunk_id, length_field);

    /*
     * In streaming mode (length_field == 0), we don't know the payload size
     * upfront. The server writes payload + padding to fill a 64-byte aligned
     * block. We need to read the rest of the 64-byte aligned block.
     *
     * If length_field > 0, it's a sized chunk - read exactly that many bytes
     * plus alignment padding.
     */
    if (length_field > 0) {
        /* Sized chunk: read payload + padding */
        uint32_t raw_size = 8 + length_field;
        uint32_t padded_size = (raw_size + CHUNK_ALIGNMENT - 1) & ~(CHUNK_ALIGNMENT - 1);
        uint32_t remaining = padded_size - 8;  /* already read 8 */

        uint8_t *data = malloc(remaining);
        if (recv_all(fd, data, remaining) < 0) {
            free(data);
            return -1;
        }

        *payload_len_out = length_field;
        if (length_field > 0) {
            *payload_out = malloc(length_field);
            memcpy(*payload_out, data, length_field);
        } else {
            *payload_out = NULL;
        }
        free(data);
    } else {
        /*
         * Streaming mode: length=0.
         * Read the remaining 56 bytes of the first 64-byte block.
         * The payload is in there (max 56 bytes for small messages).
         * For target-control messages, payloads are always small enough
         * to fit in one 64-byte block.
         */
        uint32_t remaining = CHUNK_ALIGNMENT - 8;  /* 56 bytes */
        uint8_t *data = malloc(remaining);
        if (recv_all(fd, data, remaining) < 0) {
            free(data);
            return -1;
        }

        /* We return all 56 bytes; caller parses what it needs */
        *payload_len_out = remaining;
        *payload_out = data;
    }

    return 0;
}

int main(int argc, char **argv) {
    int port = 38920;
    int num_frames = 1;

    if (argc >= 2) port = atoi(argv[1]);
    if (argc >= 3) num_frames = atoi(argv[2]);

    printf("RenderDoc Capture Trigger (v2 - 64B aligned protocol)\n");
    printf("  Socket: @renderdoc_%d\n", port);
    printf("  Frames: %d\n", num_frames);

    /* Create Unix domain socket */
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        perror("socket");
        return 1;
    }

    /* Connect to abstract Unix socket @renderdoc_<port> */
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    /* Abstract socket: first byte of sun_path is \0 */
    snprintf(addr.sun_path + 1, sizeof(addr.sun_path) - 1, "renderdoc_%d", port);
    int addr_len = offsetof(struct sockaddr_un, sun_path) + 1 + strlen(addr.sun_path + 1);

    printf("Connecting to @%s...\n", addr.sun_path + 1);

    if (connect(fd, (struct sockaddr *)&addr, addr_len) < 0) {
        perror("connect");
        close(fd);
        return 1;
    }
    printf("Connected!\n");

    /*
     * Build handshake payload:
     *   uint32 version = 6
     *   uint32 nameLen
     *   char[] name (no null terminator)
     *   uint32 forceConnection (SERIALISE_ELEMENT for bool writes uint32!)
     *
     * Wait - need to verify: does SERIALISE_ELEMENT(bool) write 1 byte or 4?
     * RenderDoc's serialiser: bool is serialised as uint8_t (1 byte).
     * Actually checking: Serialiser<SerialiserMode::Writing>::Serialise(bool)
     * writes a single byte (0 or 1).
     */
    const char *client_name = "rdoc_trigger";
    uint32_t name_len = strlen(client_name);
    uint32_t version = PROTOCOL_VERSION;
    uint8_t force = 1;  /* forceConnection = true */

    /* payload = version(4) + name_len(4) + name(name_len) + force(1) */
    uint32_t payload_size = 4 + 4 + name_len + 1;
    uint8_t *payload = malloc(payload_size);
    uint8_t *p = payload;
    memcpy(p, &version, 4); p += 4;
    memcpy(p, &name_len, 4); p += 4;
    memcpy(p, client_name, name_len); p += name_len;
    *p = force;

    printf("Sending handshake (version=%d, client='%s', force=%d, payload=%u bytes)...\n",
           version, client_name, force, payload_size);

    if (send_chunk(fd, PACKET_HANDSHAKE, payload, payload_size) < 0) {
        perror("send handshake");
        free(payload);
        close(fd);
        return 1;
    }
    free(payload);
    printf("Handshake sent!\n");

    /* Read server handshake response */
    printf("Waiting for server response...\n");

    /* Set recv timeout */
    struct timeval tv = { .tv_sec = 15, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    uint32_t resp_id;
    uint8_t *resp_data = NULL;
    uint32_t resp_len = 0;

    if (recv_chunk(fd, &resp_id, &resp_data, &resp_len) < 0) {
        printf("Failed to receive response (errno=%d: %s)\n", errno, strerror(errno));
        close(fd);
        return 1;
    }

    printf("Response: chunk_id=%u, data_len=%u\n", resp_id, resp_len);

    if (resp_id == PACKET_BUSY) {
        printf("Server is BUSY (another client connected). Use force=1 to kick.\n");
        free(resp_data);
        close(fd);
        return 1;
    }

    if (resp_id == PACKET_HANDSHAKE && resp_data && resp_len >= 4) {
        uint32_t srv_ver;
        memcpy(&srv_ver, resp_data, 4);
        printf("Server protocol version: %u\n", srv_ver);

        if (resp_len >= 8) {
            uint32_t target_len;
            memcpy(&target_len, resp_data + 4, 4);
            if (resp_len >= 8 + target_len && target_len < 1024) {
                char *target = malloc(target_len + 1);
                memcpy(target, resp_data + 8, target_len);
                target[target_len] = '\0';
                printf("Target: %s\n", target);
                free(target);

                uint32_t off = 8 + target_len;
                if (resp_len >= off + 4) {
                    uint32_t pid;
                    memcpy(&pid, resp_data + off, 4);
                    printf("PID: %u\n", pid);
                }
            }
        }
    }
    free(resp_data);

    /* Send TriggerCapture */
    printf("\nSending TriggerCapture (frames=%d)...\n", num_frames);
    uint32_t nf = (uint32_t)num_frames;
    if (send_chunk(fd, PACKET_TRIGGER_CAPTURE, &nf, 4) < 0) {
        perror("send trigger");
        close(fd);
        return 1;
    }
    printf("TriggerCapture sent!\n");

    /* Wait for NewCapture message */
    printf("Waiting for capture messages (timeout 60s)...\n");
    tv.tv_sec = 60;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    int captures_received = 0;
    time_t deadline = time(NULL) + 120;  /* generous timeout */

    while (captures_received < num_frames && time(NULL) < deadline) {
        uint32_t msg_id;
        uint8_t *msg_data = NULL;
        uint32_t msg_len = 0;

        if (recv_chunk(fd, &msg_id, &msg_data, &msg_len) < 0) {
            printf("No more messages (errno=%d: %s)\n", errno, strerror(errno));
            break;
        }

        if (msg_id == PACKET_NEW_CAPTURE) {
            captures_received++;
            printf("*** NewCapture #%d received! (%u bytes data)\n",
                   captures_received, msg_len);
            if (msg_data && msg_len >= 4) {
                uint32_t cap_id;
                memcpy(&cap_id, msg_data, 4);
                printf("    Capture ID: %u\n", cap_id);
            }
        } else if (msg_id == 11) {  /* CaptureProgress */
            if (msg_data && msg_len >= 4) {
                float progress;
                memcpy(&progress, msg_data, 4);
                printf("    Capture progress: %.0f%%\n", progress * 100);
            }
        } else {
            printf("    Message: chunk_id=%u data_len=%u\n", msg_id, msg_len);
        }

        free(msg_data);
    }

    printf("\nCaptures received: %d/%d\n", captures_received, num_frames);
    close(fd);
    return captures_received > 0 ? 0 : 1;
}
