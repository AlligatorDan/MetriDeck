// As much of the Arduino core as the sketches under tools/io_boards use, for a program on this PC. "Serial" is a socket.
#pragma once
#include <arpa/inet.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <string>

typedef uint8_t byte;
enum { LOW, HIGH };
enum { INPUT, OUTPUT, INPUT_PULLUP };
#define SERIAL_8N1 0
#define SERIAL_8E1 0

inline unsigned long micros() {
  using namespace std::chrono;
  static const auto start = steady_clock::now();
  return (unsigned long)duration_cast<microseconds>(steady_clock::now() - start).count();
}
inline unsigned long millis() { return micros() / 1000; }
inline void pinMode(int, int) {}
inline int digitalRead(int) { return LOW; }                     // a wire to ground
inline void digitalWrite(int, int value) {
  static int before = LOW;
  if (value != before) printf("LED %s\n", value ? "on" : "off");
  before = value;
}

struct SerialPort {
  int listener = -1, connection = -1;
  std::deque<uint8_t> waiting;

  void begin(unsigned long, int = SERIAL_8N1) {
    sockaddr_in where{};
    where.sin_family = AF_INET;
    where.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    socklen_t size = sizeof where;
    listener = socket(AF_INET, SOCK_STREAM, 0);
    bind(listener, (sockaddr *)&where, size);
    listen(listener, 4);
    getsockname(listener, (sockaddr *)&where, &size);
    printf("listening on 127.0.0.1:%d\n", ntohs(where.sin_port));
  }
  int available() {
    pollfd fds[] = {{listener, POLLIN, 0}, {connection, POLLIN, 0}};
    if (waiting.empty() && poll(fds, 2, 1) > 0) {
      if (fds[0].revents) {
        if (connection >= 0) close(connection);
        connection = accept(listener, nullptr, nullptr);
      } else {
        uint8_t data[256];
        ssize_t n = recv(connection, data, sizeof data, 0);
        if (n > 0) waiting.insert(waiting.end(), data, data + n);
        else { close(connection); connection = -1; }
      }
    }
    return (int)waiting.size();
  }
  int read() {
    if (waiting.empty()) return -1;
    int c = waiting.front();
    waiting.pop_front();
    return c;
  }
  size_t write(const uint8_t *data, size_t n) { return (size_t)send(connection, data, n, MSG_NOSIGNAL); }
  void println(const char *text) {
    std::string line = std::string(text) + "\r\n";
    write((const uint8_t *)line.data(), line.size());
  }
  void flush() {}
};
inline SerialPort Serial;

void setup();
void loop();
int main() {
  setvbuf(stdout, nullptr, _IOLBF, 0);
  setup();
  while (true) loop();
}
