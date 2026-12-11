#import <AppKit/AppKit.h>
#import <UserNotifications/UserNotifications.h>
#import "menubar_state.h"
#include <arpa/inet.h>
#include <dispatch/dispatch.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

static NSString *text_value(id value) {
    return [value isKindOfClass:NSString.class] ? value : nil;
}

static NSString *app_name(void) {
    return text_value([NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleDisplayName"])
        ?: @"Gemini Codex Bridge";
}

static NSDictionary *read_config(NSString *path, const char *python) {
    NSURL *script = [NSBundle.mainBundle URLForResource:@"menubar_config" withExtension:@"py"];
    if (!script || !path.length) {
        fputs("Menu bar configuration path or bundled reader is missing\n", stderr);
        return nil;
    }
    NSTask *reader = [[NSTask alloc] init];
    reader.executableURL = [NSURL fileURLWithPath:[NSString stringWithUTF8String:python]];
    reader.arguments = @[@"-I", @"-B", script.path, path];
    reader.standardInput = NSFileHandle.fileHandleWithNullDevice;
    NSPipe *output = [NSPipe pipe];
    reader.standardOutput = output;
    NSError *error = nil;
    if (![reader launchAndReturnError:&error]) {
        fprintf(stderr, "Menu bar config reader could not launch: %s (%ld)\n",
                error.domain.UTF8String, (long)error.code);
        return nil;
    }
    NSData *data = [output.fileHandleForReading readDataToEndOfFile];
    [reader waitUntilExit];
    if (reader.terminationStatus != 0) {
        return nil;
    }
    id config = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![config isKindOfClass:NSDictionary.class] || !text_value(config[@"database"]).length) {
        fputs("Menu bar config reader returned invalid settings\n", stderr);
        return nil;
    }
    return config;
}

static NSString *port_health(int port) {
    if (!port) {
        return @"未配置固定端口";
    }
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return @"探测不可用";
    }
    int error = 0;
    struct sockaddr_in address = {
        .sin_len = sizeof(address),
        .sin_family = AF_INET,
        .sin_port = htons((uint16_t)port),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    if (fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
        error = errno;
    } else if (connect(fd, (const struct sockaddr *)&address, sizeof(address)) < 0) {
        error = errno;
        if (error == EINPROGRESS) {
            struct pollfd watcher = {.fd = fd, .events = POLLOUT};
            socklen_t length = sizeof(error);
            if (poll(&watcher, 1, 150) <= 0 || getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) < 0) {
                error = ETIMEDOUT;
            }
        }
    }
    close(fd);
    return error == 0 ? @"已监听" : (error == ECONNREFUSED ? @"未监听" : @"探测不可用");
}

@interface SupervisorMenu : NSObject <NSApplicationDelegate, NSMenuDelegate, UNUserNotificationCenterDelegate>
@property(nonatomic, copy) NSDictionary *config;
@property(nonatomic, copy) NSDictionary *state;
@property(nonatomic, copy) NSString *health;
@property(nonatomic) long long lastSeenSeq;
@property(nonatomic) long long menuSeq;
@property(nonatomic) BOOL refreshing;
@property(nonatomic, strong) NSStatusItem *statusItem;
@property(nonatomic, strong) NSTimer *timer;
@property(nonatomic, strong) NSTask *testTask;
@end

@implementation SupervisorMenu

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    self.statusItem = [NSStatusBar.systemStatusBar statusItemWithLength:NSVariableStatusItemLength];
    NSMenu *menu = [[NSMenu alloc] initWithTitle:app_name()];
    menu.autoenablesItems = NO;
    menu.delegate = self;
    self.statusItem.menu = menu;
    [self menuNeedsUpdate:menu];
    [self.statusItem.button setAccessibilityLabel:app_name()];
    [self updateBadge];
    self.timer = [NSTimer timerWithTimeInterval:2.0 target:self selector:@selector(refresh:)
                                       userInfo:nil repeats:YES];
    self.timer.tolerance = 0.2;
    [NSRunLoop.mainRunLoop addTimer:self.timer forMode:NSRunLoopCommonModes];
    [self refresh:nil];
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    (void)notification;
    [self.timer invalidate];
}

- (void)refresh:(NSTimer *)timer {
    (void)timer;
    if (self.refreshing) {
        return;
    }
    self.refreshing = YES;
    NSString *database = self.config[@"database"];
    int port = [self.config[@"port"] intValue];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        @autoreleasepool {
            NSDictionary *state = read_menu_state(database);
            NSString *health = port_health(port);
            dispatch_async(dispatch_get_main_queue(), ^{
                NSNumber *sequence = state[@"event_seq"];
                if (sequence && sequence.longLongValue < self.lastSeenSeq) {
                    self.lastSeenSeq = 0;
                }
                self.state = state;
                self.health = health;
                self.refreshing = NO;
                [self updateBadge];
            });
        }
    });
}

- (void)updateBadge {
    NSDictionary *view = menu_snapshot(self.state, self.lastSeenSeq);
    self.statusItem.button.title = view[@"label"];
    self.statusItem.button.toolTip = [NSString stringWithFormat:@"%@ · %@", app_name(), view[@"state_text"]];
}

- (NSMenuItem *)addItem:(NSString *)title to:(NSMenu *)menu action:(SEL)action value:(id)value {
    NSMenuItem *item = [menu addItemWithTitle:title action:action keyEquivalent:@""];
    item.enabled = action != NULL;
    item.target = self;
    item.representedObject = value;
    return item;
}

- (void)addRun:(NSDictionary *)run to:(NSMenu *)menu {
    NSString *title = run[@"display_title"];
    NSMenuItem *item = [self addItem:title to:menu action:NULL value:nil];
    NSMenu *actions = [[NSMenu alloc] initWithTitle:title];
    actions.autoenablesItems = NO;
    item.submenu = actions;
    item.enabled = YES;
    NSString *url = run[@"open_url"];
    [self addItem:@"打开对应 Codex 会话" to:actions action:url.length ? @selector(openURL:) : NULL value:url];
    [self addItem:@"复制该任务 Gemini 接棒词" to:actions action:@selector(copyText:) value:run[@"task_gemini_prompt"]];
    [self addItem:@"复制查收词并切到 Gemini" to:actions action:@selector(openRunInGemini:) value:run[@"gemini_prompt"]];
    [self addItem:@"复制该轮 Gemini 验收指令" to:actions action:@selector(copyText:) value:run[@"gemini_prompt"]];
    NSString *run_id = run[@"run_id"];
    if (run_id.length) {
        [self addItem:@"复制 run_id" to:actions action:@selector(copyText:) value:run_id];
    }
}

- (NSArray *)orderedProjectLinks:(NSArray *)links {
    NSMutableSet *tasks = [NSMutableSet set];
    NSMutableSet *threads = [NSMutableSet set];
    for (NSDictionary *link in links) {
        NSDictionary *task = link[@"task"];
        if (task) {
            [tasks addObject:link[@"target_id"]];
            if ([task[@"thread_id"] length]) {
                [threads addObject:task[@"thread_id"]];
            }
        }
    }
    NSMutableDictionary *children = [NSMutableDictionary dictionary];
    NSMutableArray *roots = [NSMutableArray array];
    for (NSDictionary *link in links) {
        NSString *target = link[@"target_id"];
        NSString *parent = link[@"task"][@"parent_task_id"];
        if ([link[@"kind"] isEqualToString:@"codex"] && [threads containsObject:target]) {
            continue;
        }
        if (parent.length && [tasks containsObject:parent]) {
            if (!children[parent]) {
                children[parent] = [NSMutableArray array];
            }
            [children[parent] addObject:link];
        } else {
            [roots addObject:link];
        }
    }
    NSMutableArray *ordered = [NSMutableArray array];
    for (NSDictionary *link in roots) {
        [ordered addObject:link];
        if (link[@"task"]) {
            [ordered addObjectsFromArray:children[link[@"target_id"]] ?: @[]];
        }
    }
    return ordered;
}

- (void)addProjects:(NSArray *)projects to:(NSMenu *)menu {
    [self addItem:@"项目与任务" to:menu action:NULL value:nil];
    if (!projects.count) {
        [self addItem:@"暂无项目" to:menu action:NULL value:nil];
        return;
    }
    for (NSDictionary *project in projects) {
        NSMenuItem *item = [self addItem:project[@"name"] to:menu action:NULL value:nil];
        NSMenu *submenu = [[NSMenu alloc] initWithTitle:project[@"name"]];
        submenu.autoenablesItems = NO;
        item.submenu = submenu;
        item.enabled = YES;
        [self addItem:@"📋 复制 Gemini 接棒提示词" to:submenu action:@selector(copyText:) value:project[@"gemini_prompt"]];
        [self addItem:@"📋 复制 Codex / AGY 交接提示词" to:submenu action:@selector(copyText:) value:project[@"codex_agy_prompt"]];
        NSArray *links = [self orderedProjectLinks:project[@"links"]];
        if (links.count) {
            [submenu addItem:NSMenuItem.separatorItem];
        }
        for (NSDictionary *link in links) {
            NSString *kind = link[@"kind"];
            NSString *target = link[@"target_id"];
            NSString *label = link[@"label"];
            NSString *url = link[@"open_url"];
            NSDictionary *task = link[@"task"];
            if (task) {
                NSString *title = link[@"display_title"];
                NSMenuItem *taskItem = [self addItem:title to:submenu action:NULL value:nil];
                taskItem.indentationLevel = [task[@"parent_task_id"] length] ? 1 : 0;
                taskItem.toolTip = task[@"summary"];
                NSMenu *actions = [[NSMenu alloc] initWithTitle:title];
                actions.autoenablesItems = NO;
                taskItem.submenu = actions;
                taskItem.enabled = YES;
                [self addItem:@"📋 复制「项目-任务」Gemini 接棒词" to:actions
                       action:@selector(copyText:) value:link[@"gemini_prompt"]];
                [self addItem:@"打开 Codex 会话" to:actions action:url ? @selector(openURL:) : NULL value:url];
                if (!url) {
                    [self addItem:@"复制任务 ID" to:actions action:@selector(copyText:) value:target];
                }
                continue;
            }
            if (!label.length) {
                label = target;
            }
            NSString *type = [kind isEqualToString:@"codex"] ? @"Codex" :
                             [kind isEqualToString:@"gemini"] ? @"Gemini" : @"Antigravity";
            if (url) {
                NSString *title = [NSString stringWithFormat:@"打开 %@ · %@", type, label];
                [self addItem:title to:submenu action:@selector(openURL:) value:url];
            } else if ([kind isEqualToString:@"agy"]) {
                NSString *title = [NSString stringWithFormat:@"复制 Antigravity 会话 ID · %@", label];
                [self addItem:title to:submenu action:@selector(copyText:) value:target];
            }
        }
    }
}

- (void)menuNeedsUpdate:(NSMenu *)menu {
    NSDictionary *view = menu_snapshot(self.state, self.lastSeenSeq);
    self.menuSeq = [view[@"event_seq"] longLongValue];
    [menu removeAllItems];
    NSString *status = [NSString stringWithFormat:@"状态：%@", view[@"state_text"]];
    [self addItem:status to:menu action:NULL value:nil];
    NSString *summary = text_value(view[@"database_error"]) ?: view[@"summary"];
    if (summary.length) {
        [self addItem:summary to:menu action:NULL value:nil];
    }
    [menu addItem:NSMenuItem.separatorItem];
    NSArray *active = view[@"active_runs"];
    if (active.count) {
        [self addItem:@"正在执行" to:menu action:NULL value:nil];
        for (NSDictionary *run in active) {
            [self addRun:run to:menu];
        }
        [menu addItem:NSMenuItem.separatorItem];
    }
    NSArray *reviews = view[@"review_tasks"];
    if (reviews.count) {
        NSString *header = [NSString stringWithFormat:@"待验收 / 未确认 (%lu)", (unsigned long)reviews.count];
        [self addItem:header to:menu action:NULL value:nil];
        NSUInteger limit = MIN(reviews.count, 10);
        for (NSUInteger i = 0; i < limit; i++) {
            [self addRun:reviews[i] to:menu];
        }
        if (reviews.count > limit) {
            NSString *more = [NSString stringWithFormat:@"… 其余 %lu 项请在 WebUI 查看", (unsigned long)(reviews.count - limit)];
            NSString *panel = [NSString stringWithFormat:@"http://127.0.0.1:%@/ui", self.config[@"port"]];
            [self addItem:more to:menu action:@selector(openURL:) value:panel];
        }
        [menu addItem:NSMenuItem.separatorItem];
    }
    NSArray *recent = view[@"recent_runs"];
    [self addItem:recent.count ? @"最近执行" : @"最近执行：暂无" to:menu action:NULL value:nil];
    for (NSDictionary *run in recent) {
        [self addRun:run to:menu];
    }
    [menu addItem:NSMenuItem.separatorItem];
    [self addProjects:view[@"projects"] to:menu];
    [menu addItem:NSMenuItem.separatorItem];

    [self addItem:@"标为已读" to:menu action:self.menuSeq ? @selector(markRead:) : NULL value:@(self.menuSeq)];
    NSString *drive = text_value(self.config[@"drive"]);
    if (drive.length) {
        [self addItem:@"打开 CodexOutputs 云盘目录" to:menu action:@selector(openDrive:) value:drive];
    }
    [self addItem:@"测试完成提醒" to:menu action:self.testTask.running ? NULL : @selector(testNotification:) value:nil];
    [self addItem:@"打开通知设置" to:menu action:@selector(openNotificationSettings:) value:nil];
    NSString *panel = [NSString stringWithFormat:@"http://127.0.0.1:%@/ui", self.config[@"port"]];
    [self addItem:@"⚙️ 打开任务与会话绑定面板" to:menu action:@selector(openURL:) value:panel];
    [menu addItem:NSMenuItem.separatorItem];
    NSString *health = [NSString stringWithFormat:@"桥接端口 127.0.0.1:%@：%@", self.config[@"port"],
                        self.health ?: @"检测中"];
    [self addItem:health to:menu action:NULL value:nil];
    [self addItem:@"退出菜单栏" to:menu action:@selector(quit:) value:nil];
}

- (void)menuWillOpen:(NSMenu *)menu {
    (void)menu;
    [self acknowledge:self.menuSeq];
}

- (void)acknowledge:(long long)sequence {
    self.lastSeenSeq = MAX(self.lastSeenSeq, sequence);
    [self updateBadge];
}

- (void)markRead:(NSMenuItem *)sender {
    [self acknowledge:[sender.representedObject longLongValue]];
}

- (void)copyText:(NSMenuItem *)sender {
    NSPasteboard *pasteboard = NSPasteboard.generalPasteboard;
    [pasteboard clearContents];
    [pasteboard setString:sender.representedObject forType:NSPasteboardTypeString];
}

- (void)activateGeminiWithPrompt:(NSString *)prompt {
    if (!prompt.length) return;
    NSPasteboard *pasteboard = NSPasteboard.generalPasteboard;
    [pasteboard clearContents];
    if (![pasteboard setString:prompt forType:NSPasteboardTypeString]) {
        NSBeep();
        return;
    }
    NSURL *app = [NSURL fileURLWithPath:@"/Applications/Gemini.app" isDirectory:YES];
    NSWorkspaceOpenConfiguration *options = NSWorkspaceOpenConfiguration.configuration;
    options.activates = YES;
    [NSWorkspace.sharedWorkspace openApplicationAtURL:app configuration:options
                                  completionHandler:^(NSRunningApplication *application, NSError *error) {
        (void)application;
        if (error) dispatch_async(dispatch_get_main_queue(), ^{ NSBeep(); });
    }];
}

- (void)openRunInGemini:(NSMenuItem *)sender {
    [self activateGeminiWithPrompt:text_value(sender.representedObject)];
}

- (void)userNotificationCenter:(UNUserNotificationCenter *)center
        didReceiveNotificationResponse:(UNNotificationResponse *)response
        withCompletionHandler:(void (^)(void))completionHandler {
    NSString *runID = text_value(response.notification.request.content.userInfo[@"run_id"]);
    BOOL open = [response.actionIdentifier isEqualToString:UNNotificationDefaultActionIdentifier]
                && runID.length && [[NSUUID alloc] initWithUUIDString:runID] != nil;
    dispatch_async(dispatch_get_main_queue(), ^{
        if (open) [self activateGeminiWithPrompt:gemini_prompt(runID)];
        completionHandler();
    });
}

- (void)userNotificationCenter:(UNUserNotificationCenter *)center
        willPresentNotification:(UNNotification *)notification
        withCompletionHandler:(void (^)(UNNotificationPresentationOptions))completionHandler {
    completionHandler(UNNotificationPresentationOptionBanner | UNNotificationPresentationOptionSound);
}

- (void)openURL:(NSMenuItem *)sender {
    NSURL *url = [NSURL URLWithString:sender.representedObject];
    if (!url || ![NSWorkspace.sharedWorkspace openURL:url]) {
        NSBeep();
    }
}

- (void)openDrive:(NSMenuItem *)sender {
    NSString *path = sender.representedObject;
    // Only probe the File Provider mount on an explicit click.
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        BOOL directory = NO;
        BOOL exists = [NSFileManager.defaultManager fileExistsAtPath:path isDirectory:&directory];
        dispatch_async(dispatch_get_main_queue(), ^{
            if (!exists || !directory ||
                ![NSWorkspace.sharedWorkspace openURL:[NSURL fileURLWithPath:path isDirectory:YES]]) {
                NSBeep();
            }
        });
    });
}

- (void)testNotification:(NSMenuItem *)sender {
    (void)sender;
    if (self.testTask.running) {
        return;
    }
    NSTask *test = [[NSTask alloc] init];
    test.executableURL = NSBundle.mainBundle.executableURL;
    test.arguments = @[@"--notify-run", NSUUID.UUID.UUIDString, [NSString stringWithFormat:@"%@ · 已完成", app_name()], @"这是一条本机通知测试。"];
    test.standardInput = NSFileHandle.fileHandleWithNullDevice;
    test.standardOutput = NSFileHandle.fileHandleWithNullDevice;
    NSError *error = nil;
    if ([test launchAndReturnError:&error]) {
        self.testTask = test;
    } else {
        fprintf(stderr, "Menu bar notification helper could not launch: %s (%ld)\n",
                error.domain.UTF8String, (long)error.code);
    }
}

- (void)openNotificationSettings:(NSMenuItem *)sender {
    (void)sender;
    [NSWorkspace.sharedWorkspace openURL:[NSURL URLWithString:
        @"x-apple.systempreferences:com.apple.Notifications-Settings.extension"]];
}

- (void)quit:(NSMenuItem *)sender {
    [NSApp terminate:sender];
}

@end

int menubar_main(int argc, char *argv[], const char *python) {
    @autoreleasepool {
        BOOL snapshot = strcmp(argv[1], "--menubar-snapshot") == 0;
        long long last_seen = 0;
        if ((argc != 4 && !(snapshot && argc == 6)) || strcmp(argv[2], "--config") != 0) {
            fputs("Use --menubar or --menubar-snapshot with --config PATH\n", stderr);
            return 64;
        }
        if (argc == 6) {
            char *end = NULL;
            errno = 0;
            last_seen = strtoll(argv[5], &end, 10);
            if (strcmp(argv[4], "--last-seen-seq") != 0 || end == argv[5] || *end || errno || last_seen < 0) {
                fputs("--last-seen-seq must be a nonnegative event sequence\n", stderr);
                return 64;
            }
        }
        NSDictionary *config = read_config([NSString stringWithUTF8String:argv[3]], python);
        if (!config) {
            return EXIT_FAILURE;
        }
        if (snapshot) {
            NSDictionary *state = read_menu_state(config[@"database"]);
            NSMutableDictionary *view = [menu_snapshot(state, last_seen) mutableCopy];
            view[@"port"] = config[@"port"];
            NSData *json = [NSJSONSerialization dataWithJSONObject:view options:NSJSONWritingSortedKeys error:NULL];
            if (!json) {
                return EXIT_FAILURE;
            }
            fwrite(json.bytes, 1, json.length, stdout);
            fputc('\n', stdout);
            return EXIT_SUCCESS;
        }

        NSApplication *application = NSApplication.sharedApplication;
        [application setActivationPolicy:NSApplicationActivationPolicyAccessory];
        __attribute__((objc_precise_lifetime)) SupervisorMenu *controller = [[SupervisorMenu alloc] init];
        controller.config = config;
        application.delegate = controller;
        UNUserNotificationCenter.currentNotificationCenter.delegate = controller;
        [application run];
        return EXIT_SUCCESS;
    }
}
