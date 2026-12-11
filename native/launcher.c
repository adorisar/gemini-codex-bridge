#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

#include "command.h"

extern char **environ;

#ifdef GCB_DESKTOP
int notify_run(const char *identifier, const char *title, const char *body);
int menubar_main(int argc, char *argv[], const char *python);
#endif

static void wakeup(int signum) {
    (void)signum;
}

static int spawn_target(pid_t *child, char *const argv[], const sigset_t *mask,
                        const sigset_t *signals) {
    posix_spawnattr_t attributes;
    int error = posix_spawnattr_init(&attributes);
    if (error != 0) {
        return error;
    }
    if ((error = posix_spawnattr_setsigmask(&attributes, mask)) == 0 &&
        (error = posix_spawnattr_setsigdefault(&attributes, signals)) == 0 &&
        (error = posix_spawnattr_setflags(
             &attributes, POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF)) == 0) {
        error = posix_spawn(child, argv[0], NULL, &attributes, argv, environ);
    }
    posix_spawnattr_destroy(&attributes);
    return error;
}

static int signal_exit(int signum) {
    struct sigaction action = {.sa_handler = SIG_DFL};
    sigemptyset(&action.sa_mask);
    sigaction(signum, &action, NULL);
    sigset_t unblocked;
    sigemptyset(&unblocked);
    sigaddset(&unblocked, signum);
    sigprocmask(SIG_UNBLOCK, &unblocked, NULL);
    raise(signum);
    return 128 + signum;
}

static int wait_for_target(pid_t child, const sigset_t *signals) {
    for (;;) {
        int status;
        pid_t finished = waitpid(child, &status, WNOHANG);
        if (finished == child) {
            if (WIFEXITED(status)) {
                return WEXITSTATUS(status);
            }
            if (WIFSIGNALED(status)) {
                return signal_exit(WTERMSIG(status));
            }
        }
        if (finished < 0 && errno != EINTR) {
            return 125;
        }

        // Signals stay blocked until sigwait consumes them. Only this loop
        // signals the child, so it cannot signal a PID after reaping it.
        int signum;
        int error = sigwait(signals, &signum);
        if (error == EINTR) {
            continue;
        }
        if (error != 0) {
            kill(child, SIGTERM);
            while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {
            }
            return 125;
        }
        if (signum != SIGCHLD) {
            kill(child, signum);
        }
    }
}

static int failure(const char *operation, int error, int status) {
    fprintf(stderr, "MCP launcher: %s: %s\n", operation, strerror(error));
    return status;
}

int main(int argc, char **argv) {
#ifdef GCB_DESKTOP
    if (argc > 1 && strcmp(argv[1], "--notify-run") == 0) {
        return argc == 5 ? notify_run(argv[2], argv[3], argv[4]) : 64;
    }
    if (argc > 1 && (strcmp(argv[1], "--menubar") == 0 ||
                     strcmp(argv[1], "--menubar-snapshot") == 0)) {
        return menubar_main(argc, argv, GCB_CONFIG_PYTHON);
    }
#endif
    const int observed[] = {SIGTERM, SIGINT, SIGCHLD};
    sigset_t signals, child_mask;
    sigemptyset(&signals);
    for (size_t i = 0; i < sizeof observed / sizeof observed[0]; i++) {
        sigaddset(&signals, observed[i]);
    }
    if (sigprocmask(SIG_BLOCK, &signals, &child_mask) < 0) {
        return failure("block signals", errno, 125);
    }
    struct sigaction action = {.sa_handler = wakeup, .sa_flags = SA_NOCLDSTOP};
    sigemptyset(&action.sa_mask);
    for (size_t i = 0; i < sizeof observed / sizeof observed[0]; i++) {
        sigdelset(&child_mask, observed[i]);
        if (sigaction(observed[i], &action, NULL) < 0) {
            return failure("set signal disposition", errno, 125);
        }
    }

    const size_t prefix = sizeof target_command / sizeof target_command[0];
    char **arguments = calloc(prefix + (size_t)argc, sizeof *arguments);
    if (arguments == NULL) {
        return failure("allocate arguments", errno, 125);
    }
    memcpy(arguments, target_command, sizeof target_command);
    memcpy(arguments + prefix, argv + 1, (size_t)argc * sizeof *arguments);

    pid_t child;
    int error = spawn_target(&child, arguments, &child_mask, &signals);
    free(arguments);
    if (error != 0) {
        return failure(target_command[0], error, error == ENOENT ? 127 : 126);
    }

    // The child owns the inherited streams. Closing our copies preserves EOF
    // and broken-pipe behavior even if the child closes a stream before exit.
    close(STDIN_FILENO);
    close(STDOUT_FILENO);
    close(STDERR_FILENO);
    return wait_for_target(child, &signals);
}
