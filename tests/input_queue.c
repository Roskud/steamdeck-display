/* Use the real queue and socket writes, with no display or desktop input. */
#include "../client/src/net.c"
#include <assert.h>

void app_wake(App *app) { (void)app; }

static void input(Net *n, int kind, int id, int state, int x) {
    uint8_t event[DD_INPUT_EVENT_SIZE] = {kind, id, state};
    wr32(event + 4, x);
    net_send_input(n, event, sizeof(event));
}

int main(void) {
    int pair[2], pipefd[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0, pair) == 0);
    assert(pipe2(pipefd, O_NONBLOCK) == 0);
    Net n = {.conn_fd = pair[0], .wake_w = pipefd[1], .tx_lock = SDL_CreateMutex()};
    assert(n.tx_lock);
    uint8_t buf[4096] = {0};
    const int size = DD_HEADER_SIZE + DD_INPUT_EVENT_SIZE;
    input(&n, DD_IN_KEY, 0, 1, 42); /* still waiting for the new host */
    assert(!n.tx_len && read(pair[1], buf, sizeof(buf)) < 0 && errno == EAGAIN);
    /* A silent host must not provoke a restart storm. */
    uint64_t now = 1000;
    for (int attempt = 0; attempt < 6; attempt++) {
        request_keyframe(&n, now);
        assert(n.tx_len == DD_HEADER_SIZE && n.tx[4] == DD_MSG_REQUEST_IDR);
        assert(n.next_idr_us - now == (IDR_REQUEST_INTERVAL_US << (attempt < 3 ? attempt : 3)));
        request_keyframe(&n, n.next_idr_us - 1);
        assert(n.tx_len == DD_HEADER_SIZE);
        conn_flush(&n);
        assert(read(pair[1], buf, sizeof(buf)) == DD_HEADER_SIZE);
        now = n.next_idr_us;
    }
    n.input_ready = true;
    input(&n, DD_IN_MOUSE_ABS, 0, 0, 9);
    assert(n.tx_len == 0 && read(pair[1], buf, sizeof(buf)) == size);
    assert(rd32(buf + DD_HEADER_SIZE + 4) == 9);

    while (write(pair[0], buf, sizeof(buf)) > 0) {}
    assert(errno == EAGAIN);
    input(&n, DD_IN_TOUCH_DOWN, 1, 1, 0);
    for (int i = 1; i <= 10000; i++) input(&n, DD_IN_TOUCH_MOVE, 1, 1, i);
    input(&n, DD_IN_TOUCH_MOVE, 2, 1, 7);
    input(&n, DD_IN_TOUCH_UP, 1, 0, 10000);
    input(&n, DD_IN_MOUSE_ABS, 0, 0, 44);
    input(&n, DD_IN_MOUSE_BUTTON, 1, 1, 0);
    input(&n, DD_IN_MOUSE_ABS, 0, 0, 88);
    input(&n, DD_IN_MOUSE_BUTTON, 1, 0, 0);
    assert(n.tx_len == 8 * size);
    while (read(pair[1], buf, sizeof(buf)) > 0) {}
    conn_flush(&n);
    assert(read(pair[1], buf, sizeof(buf)) == 8 * size);
    assert(buf[DD_HEADER_SIZE] == DD_IN_TOUCH_DOWN);
    assert(rd32(buf + size + DD_HEADER_SIZE + 4) == 10000);
    assert(buf[2 * size + DD_HEADER_SIZE + 1] == 2);
    assert(buf[3 * size + DD_HEADER_SIZE] == DD_IN_TOUCH_UP);
    assert(rd32(buf + 4 * size + DD_HEADER_SIZE + 4) == 44);
    assert(rd32(buf + 6 * size + DD_HEADER_SIZE + 4) == 88);
    assert(buf[7 * size + DD_HEADER_SIZE + 2] == 0);

    while (write(pair[0], buf, sizeof(buf)) > 0) {}
    input(&n, DD_IN_MOUSE_ABS, 0, 0, 101);
    assert(n.tx_len == size);
    tx_consume(&n, 3);  /* the first three header bytes have already gone out */
    input(&n, DD_IN_MOUSE_ABS, 0, 0, 102);
    input(&n, DD_IN_MOUSE_ABS, 0, 0, 103);
    assert(n.tx_len == 2 * size - 3);
    assert(rd32(n.tx + DD_HEADER_SIZE + 4 - 3) == 101);
    assert(rd32(n.tx + size + DD_HEADER_SIZE + 4 - 3) == 103);
    for (int i = 0; i < 20000; i++) input(&n, DD_IN_TOUCH_MOVE, i % 2, 1, i);
    assert(n.tx_len < TX_LIMIT && !n.want_disconnect);
    input(&n, DD_IN_KEY, 0, 0, 42);
    assert(n.tx[n.tx_len - DD_INPUT_EVENT_SIZE] == DD_IN_KEY);
    for (int i = 0; i < 20000; i++) input(&n, DD_IN_KEY, 0, 1, 42);
    assert(n.want_disconnect && n.tx_len <= TX_LIMIT);

    free(n.tx);
    SDL_DestroyMutex(n.tx_lock);
    close(pair[0]); close(pair[1]); close(pipefd[0]); close(pipefd[1]);
    return 0;
}
