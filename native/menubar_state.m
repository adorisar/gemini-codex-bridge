#import "menubar_state.h"
#include <dispatch/dispatch.h>
#include <fcntl.h>
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

#define ACTIVE_STATES "('dispatching','running','waiting_input','cancelling','uncertain')"
#define RUN_SUMMARY(limit) \
    "substr(COALESCE(NULLIF(CASE WHEN json_valid(r.report)" \
    " THEN json_extract(r.report,'$.summary') END,''),NULLIF(r.action,''),r.error,''),1," limit ")"
#define DETAILED_RUN \
    "SELECT r.id,r.state,substr(t.name,1,72)," \
    " COALESCE((SELECT MAX(seq) FROM events WHERE run=r.id AND kind=r.state),0)," \
    " " RUN_SUMMARY("110") "," \
    " CASE WHEN r.executor='codex' THEN r.thread END,%@,r.task" \
    " FROM runs r JOIN tasks t ON t.id=r.task"

static NSString *const active_sql = @DETAILED_RUN
    " WHERE r.state IN " ACTIVE_STATES
    " ORDER BY CASE r.state WHEN 'waiting_input' THEN 0 WHEN 'uncertain' THEN 1 ELSE 2 END,r.rowid";

// Once nothing can run or needs attention, use settlement order for the badge.
static NSString *const focus_sql = @DETAILED_RUN
    " WHERE r.id=COALESCE("
    " (SELECT id FROM runs WHERE state IN ('queued','waiting_quota','waiting_memory')"
    " ORDER BY rowid DESC LIMIT 1),"
    " (SELECT e.run FROM events e JOIN runs current ON current.id=e.run AND current.state=e.kind"
    " WHERE e.kind IN ('completed','failed','cancelled') ORDER BY e.seq DESC LIMIT 1),"
    " (SELECT id FROM runs ORDER BY rowid DESC LIMIT 1))";

static NSString *const recent_sql = @DETAILED_RUN
    " WHERE r.state NOT IN " ACTIVE_STATES " ORDER BY r.rowid DESC LIMIT 3";

static const char projects_sql[] =
    "SELECT id,slug,substr(name,1,120),key_docs,substr(memory_tag,1,120)"
    " FROM projects ORDER BY name COLLATE NOCASE,slug";

static NSString *const project_links_sql =
    @"SELECT project,id,kind,target_id,substr(label,1,120),role,url,sort_order"
    " FROM project_links %@ ORDER BY project,sort_order,created_at,id";

static NSString *const task_sql =
    @"SELECT t.id,substr(t.name,1,160),t.phase,t.plan,r.id,r.state," RUN_SUMMARY("240") ","
    " b.thread,%@,%@,%@"
    " FROM tasks t"
    " LEFT JOIN runs r ON r.id=(SELECT id FROM runs WHERE task=t.id ORDER BY rowid DESC LIMIT 1)"
    " LEFT JOIN bindings b ON b.task=t.id AND b.version=t.binding AND b.executor='codex'"
    " WHERE t.id=?";

static NSString *column_text(sqlite3_stmt *statement, int column) {
    const char *text = (const char *)sqlite3_column_text(statement, column);
    return text ? ([NSString stringWithUTF8String:text] ?: @"") : @"";
}

static NSString *single_line(NSString *text) {
    return [[text componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet]
            componentsJoinedByString:@" "];
}

static void read_session(sqlite3_stmt *statement, int thread_column, NSMutableDictionary *entry) {
    entry[@"thread_id"] = column_text(statement, thread_column);
    entry[@"parent_task_id"] = column_text(statement, thread_column + 1);
    entry[@"session_role"] = column_text(statement, thread_column + 2);
    entry[@"session_name"] = single_line(column_text(statement, thread_column + 3));
    entry[@"source_chat"] = single_line(column_text(statement, thread_column + 4));
}

static int read_runs(sqlite3 *db, NSString *sql, NSString *columns, NSMutableArray *runs) {
    sqlite3_stmt *statement = NULL;
    NSString *query = [NSString stringWithFormat:sql, columns];
    int code = sqlite3_prepare_v2(db, query.UTF8String, -1, &statement, NULL);
    if (code == SQLITE_OK) {
        while ((code = sqlite3_step(statement)) == SQLITE_ROW) {
            NSString *run_id = column_text(statement, 0);
            NSMutableDictionary *run = [@{
                @"run_id": run_id,
                @"short_id": [run_id substringToIndex:MIN(run_id.length, 8)],
                @"state": column_text(statement, 1),
                @"task_name": single_line(column_text(statement, 2)),
                @"state_event_seq": @(sqlite3_column_int64(statement, 3)),
                @"summary": single_line(column_text(statement, 4)),
                @"task_id": column_text(statement, 10),
            } mutableCopy];
            read_session(statement, 5, run);
            [runs addObject:run];
        }
    }
    sqlite3_finalize(statement);
    return code == SQLITE_DONE ? SQLITE_OK : code;
}

static int read_event_sequence(sqlite3 *db, long long *sequence) {
    sqlite3_stmt *statement = NULL;
    int code = sqlite3_prepare_v2(db, "SELECT COALESCE(MAX(seq),0) FROM events",
                                 -1, &statement, NULL);
    if (code == SQLITE_OK && (code = sqlite3_step(statement)) == SQLITE_ROW) {
        *sequence = sqlite3_column_int64(statement, 0);
        code = SQLITE_OK;
    }
    sqlite3_finalize(statement);
    return code;
}

static NSArray *key_documents(NSString *encoded) {
    NSData *data = [encoded dataUsingEncoding:NSUTF8StringEncoding];
    if (!data.length || data.length > 16384) {
        return @[];
    }
    id parsed = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    NSMutableArray *docs = [NSMutableArray array];
    if ([parsed isKindOfClass:NSArray.class]) {
        NSUInteger length = 0;
        for (id item in parsed) {
            if (![item isKindOfClass:NSString.class]) {
                continue;
            }
            NSString *value = single_line(item);
            if (!value.length || value.length > 320) {
                continue;
            }
            if (docs.count == 12 || length + value.length + 1 > 1500) {
                break;
            }
            [docs addObject:value];
            length += value.length + 1;
        }
    }
    return docs;
}

static NSString *project_link_url(NSString *kind, NSString *target, NSString *value) {
    if ([kind isEqualToString:@"codex"]) {
        NSCharacterSet *allowed = [NSCharacterSet characterSetWithCharactersInString:
            @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"];
        if (target.length && target.length <= 128 &&
            [target rangeOfCharacterFromSet:allowed.invertedSet].location == NSNotFound) {
            return [@"codex://threads/" stringByAppendingString:target];
        }
        return nil;
    }
    if ((![kind isEqualToString:@"gemini"] && ![kind isEqualToString:@"agy"]) ||
        !value.length || value.length > 4096 || [value containsString:@"\\"] ||
        [value rangeOfCharacterFromSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].location != NSNotFound ||
        [value rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound) {
        return nil;
    }
    NSURLComponents *url = [NSURLComponents componentsWithString:value];
    NSString *scheme = url.scheme.lowercaseString;
    if (([scheme isEqualToString:@"http"] || [scheme isEqualToString:@"https"]) &&
        url.host.length && !url.user && !url.password && url.URL) {
        return url.URL.absoluteString;
    }
    return nil;
}

static BOOL has_task_column(sqlite3 *db, const char *column);

static int read_project_links(sqlite3 *db, NSDictionary *by_id) {
    sqlite3_stmt *statement = NULL;
    NSString *filter = has_task_column(db, "archived") ?
        @"WHERE kind!='task' OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=target_id AND t.archived=1)" : @"";
    NSString *query = [NSString stringWithFormat:project_links_sql, filter];
    int code = sqlite3_prepare_v2(db, query.UTF8String, -1, &statement, NULL);
    if (code == SQLITE_OK) {
        while ((code = sqlite3_step(statement)) == SQLITE_ROW) {
            NSMutableArray *links = by_id[column_text(statement, 0)][@"links"];
            NSString *kind = column_text(statement, 2);
            NSString *target = column_text(statement, 3);
            NSString *url = column_text(statement, 6);
            NSMutableDictionary *link = [@{
                @"id": column_text(statement, 1),
                @"kind": kind,
                @"target_id": target,
                @"label": single_line(column_text(statement, 4)),
                @"role": single_line(column_text(statement, 5)),
                @"url": url,
                @"sort_order": @(sqlite3_column_int64(statement, 7)),
            } mutableCopy];
            NSString *open_url = project_link_url(kind, target, url);
            if (open_url) {
                link[@"open_url"] = open_url;
            }
            [links addObject:link];
        }
    }
    sqlite3_finalize(statement);
    return code == SQLITE_DONE ? SQLITE_OK : code;
}

static int read_projects(sqlite3 *db, NSMutableArray *projects) {
    sqlite3_stmt *statement = NULL;
    int code = sqlite3_prepare_v2(db,
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('projects','project_links')",
        -1, &statement, NULL);
    BOOL available = NO;
    if (code == SQLITE_OK && (code = sqlite3_step(statement)) == SQLITE_ROW) {
        available = sqlite3_column_int(statement, 0) == 2;
        code = SQLITE_OK;
    }
    sqlite3_finalize(statement);
    if (code != SQLITE_OK || !available) {
        return code;
    }

    statement = NULL;
    NSMutableDictionary *by_id = [NSMutableDictionary dictionary];
    code = sqlite3_prepare_v2(db, projects_sql, -1, &statement, NULL);
    if (code == SQLITE_OK) {
        while ((code = sqlite3_step(statement)) == SQLITE_ROW) {
            NSString *project_id = column_text(statement, 0);
            NSDictionary *project = @{
                @"id": project_id,
                @"slug": column_text(statement, 1),
                @"name": single_line(column_text(statement, 2)),
                @"key_docs": key_documents(column_text(statement, 3)),
                @"memory_tag": single_line(column_text(statement, 4)),
                @"links": [NSMutableArray array],
            };
            by_id[project_id] = project;
            [projects addObject:project];
        }
    }
    sqlite3_finalize(statement);
    return code == SQLITE_DONE ? read_project_links(db, by_id) : code;
}

static BOOL has_task_column(sqlite3 *db, const char *column) {
    return sqlite3_table_column_metadata(db, NULL, "tasks", column, NULL, NULL,
                                         NULL, NULL, NULL) == SQLITE_OK;
}

static int read_tasks(sqlite3 *db, NSSet *ids, NSString *session_columns, NSMutableDictionary *tasks) {
    if (!ids.count) {
        return SQLITE_OK;
    }
    NSString *fallback = @"(SELECT workspace FROM meta LIMIT 1)";
    NSString *workspace = has_task_column(db, "workspace") ?
        [NSString stringWithFormat:@"COALESCE(NULLIF(t.workspace,''),%@)", fallback] : fallback;
    NSString *worktree = has_task_column(db, "worktree_path") ? @"t.worktree_path,t.worktree_branch" : @"'',''";
    NSString *query = [NSString stringWithFormat:task_sql, session_columns, workspace, worktree];
    sqlite3_stmt *statement = NULL;
    int code = sqlite3_prepare_v2(db, query.UTF8String, -1, &statement, NULL);
    for (NSString *ident in ids) {
        if (code != SQLITE_OK || (code = sqlite3_bind_text(statement, 1, ident.UTF8String, -1, SQLITE_TRANSIENT)) != SQLITE_OK) {
            break;
        }
        code = sqlite3_step(statement);
        if (code == SQLITE_ROW) {
            NSMutableDictionary *task = [@{
                @"task_id": column_text(statement, 0),
                @"name": single_line(column_text(statement, 1)),
                @"phase": column_text(statement, 2),
                @"plan_version": @(sqlite3_column_int64(statement, 3)),
                @"run_id": column_text(statement, 4),
                @"run_state": column_text(statement, 5),
                @"summary": single_line(column_text(statement, 6)),
                @"workspace": column_text(statement, 12),
                @"worktree_path": column_text(statement, 13),
                @"worktree_branch": column_text(statement, 14),
            } mutableCopy];
            read_session(statement, 7, task);
            tasks[ident] = task;
        }
        if (code == SQLITE_ROW || code == SQLITE_DONE) {
            code = sqlite3_reset(statement);
        }
    }
    sqlite3_finalize(statement);
    return code;
}

static NSDictionary *read_codex_titles(NSSet *thread_ids) {
    if (!thread_ids.count) {
        return @{};
    }
    NSString *home = NSProcessInfo.processInfo.environment[@"CODEX_HOME"];
    NSString *directory = [(home.length ? home : @"~/.codex") stringByExpandingTildeInPath];
    NSString *path = [directory stringByAppendingPathComponent:@"session_index.jsonl"];
    int fd = open(path.fileSystemRepresentation, O_RDONLY | O_NONBLOCK);
    if (fd < 0) {
        return @{};
    }
    struct stat info;
    FILE *file = fstat(fd, &info) == 0 && S_ISREG(info.st_mode) ? fdopen(fd, "r") : NULL;
    if (!file) {
        close(fd);
        return @{};
    }
    NSMutableDictionary *titles = [NSMutableDictionary dictionary];
    char *line = NULL;
    size_t capacity = 0;
    ssize_t length;
    while ((length = getline(&line, &capacity, file)) >= 0) {
        @autoreleasepool {
            NSData *data = [NSData dataWithBytesNoCopy:line length:(NSUInteger)length freeWhenDone:NO];
            id entry = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
            if ([entry isKindOfClass:NSDictionary.class]) {
                id thread = entry[@"id"], title = entry[@"thread_name"];
                if ([thread isKindOfClass:NSString.class] && [thread_ids containsObject:thread] &&
                    [title isKindOfClass:NSString.class]) {
                    titles[thread] = [single_line(title) stringByTrimmingCharactersInSet:
                                      NSCharacterSet.whitespaceAndNewlineCharacterSet];
                }
            }
        }
    }
    free(line);
    fclose(file);
    return titles;
}

NSDictionary *read_menu_state(NSString *database) {
    sqlite3 *db = NULL;
    NSURL *file = [NSURL fileURLWithPath:database isDirectory:NO];
    NSURLComponents *uri = [NSURLComponents componentsWithURL:file resolvingAgainstBaseURL:NO];
    // Keep WAL sidecar access read-only too if an operator has enabled WAL.
    uri.query = @"mode=ro&readonly_shm=1";
    int code = sqlite3_open_v2(uri.string.UTF8String, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, NULL);
    if (code == SQLITE_OK) {
        code = sqlite3_busy_timeout(db, 200);
    }
    if (code == SQLITE_OK) {
        // All reads see one committed snapshot. Close after each poll.
        code = sqlite3_exec(db, "PRAGMA query_only=ON; PRAGMA temp_store=MEMORY; BEGIN",
                            NULL, NULL, NULL);
    }

    long long sequence = 0;
    NSMutableArray *focus = [NSMutableArray arrayWithCapacity:1];
    NSMutableArray *active = [NSMutableArray array];
    NSMutableArray *recent = [NSMutableArray arrayWithCapacity:3];
    NSMutableArray *projects = [NSMutableArray array];
    NSString *columns = @"'', 'main', '', ''";
    if (code == SQLITE_OK) {
        code = read_event_sequence(db, &sequence);
        if (has_task_column(db, "session_name")) {
            columns = @"t.parent_task,t.session_role,substr(t.session_name,1,160),substr(t.source_chat,1,160)";
        }
    }
    if (code == SQLITE_OK) {
        code = read_runs(db, active_sql, columns, active);
    }
    if (code == SQLITE_OK && !active.count) {
        code = read_runs(db, focus_sql, columns, focus);
    }
    if (code == SQLITE_OK) {
        code = read_runs(db, recent_sql, columns, recent);
    }
    if (code == SQLITE_OK) {
        code = read_projects(db, projects);
    }
    NSArray *runs = [[active arrayByAddingObjectsFromArray:focus] arrayByAddingObjectsFromArray:recent];
    NSMutableDictionary *tasks = [NSMutableDictionary dictionary];
    if (code == SQLITE_OK) {
        NSMutableSet *ids = [NSMutableSet setWithArray:[runs valueForKey:@"task_id"]];
        for (NSDictionary *project in projects) {
            for (NSDictionary *link in project[@"links"]) {
                if ([link[@"kind"] isEqualToString:@"task"]) {
                    [ids addObject:link[@"target_id"]];
                }
            }
        }
        code = read_tasks(db, ids, columns, tasks);
    }
    NSString *error = code == SQLITE_OK ? nil :
        [NSString stringWithUTF8String:db ? sqlite3_errmsg(db) : sqlite3_errstr(code)];
    sqlite3_close(db);
    if (code != SQLITE_OK) {
        return @{@"database_error": error ?: @"SQLite read failed"};
    }
    NSArray *sessions = [runs arrayByAddingObjectsFromArray:tasks.allValues];
    NSMutableSet *threads = [NSMutableSet set];
    for (NSDictionary *session in sessions) {
        NSString *thread = session[@"thread_id"];
        if (thread.length) {
            [threads addObject:thread];
        }
    }
    NSDictionary *titles = read_codex_titles(threads);
    for (NSMutableDictionary *session in sessions) {
        session[@"codex_title"] = titles[session[@"thread_id"]] ?: @"";
    }
    return @{
        @"event_seq": @(sequence),
        @"focus": active.firstObject ?: focus.firstObject ?: NSNull.null,
        @"active_runs": active,
        @"recent_runs": recent,
        @"projects": projects,
        @"tasks": tasks,
    };
}

// Full status text, compact icon, level, and optional badge text.
static NSArray<NSString *> *presentation(NSString *state) {
    static NSDictionary<NSString *, NSArray<NSString *> *> *labels;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        labels = @{
            @"queued": @[@"等待执行", @"🔵", @"running", @"监工中"],
            @"dispatching": @[@"正在派发", @"🔵", @"running", @"监工中"],
            @"running": @[@"执行中", @"🔵", @"running", @"监工中"],
            @"cancelling": @[@"正在取消", @"🔵", @"running", @"监工中"],
            @"waiting_input": @[@"等待输入", @"🟠", @"attention", @"待处理"],
            @"waiting_quota": @[@"等待额度", @"🟠", @"attention", @"待处理"],
            @"waiting_memory": @[@"等待记忆", @"🟠", @"attention", @"待处理"],
            @"uncertain": @[@"结果待确认", @"🟠", @"attention", @"待处理"],
            @"completed": @[@"已完成", @"🟢", @"completed", @"已完成"],
            @"failed": @[@"执行失败", @"🔴", @"failed", @"失败"],
            @"cancelled": @[@"已取消", @"⚪️", @"idle", @""],
            @"idle": @[@"待命", @"☁️", @"idle", @""],
            @"unavailable": @[@"状态暂不可读", @"🟠", @"unavailable", @"暂不可读"],
        };
    });
    return labels[state] ?: @[@"未知状态", @"🟠", @"attention", @"待处理"];
}

static NSString *short_title(NSString *text, NSUInteger limit) {
    if (text.length <= limit) {
        return text ?: @"";
    }
    NSRange prefix = [text rangeOfComposedCharacterSequencesForRange:NSMakeRange(0, limit - 1)];
    return [[text substringWithRange:prefix] stringByAppendingString:@"…"];
}

static NSString *session_label(NSString *name, NSDictionary *session, BOOL include_source) {
    NSString *heading = short_title(name, 30);
    NSString *title = session[@"codex_title"];
    if (title.length && ![title isEqualToString:name]) {
        heading = [heading stringByAppendingFormat:@"（%@）", short_title(title, 30)];
    }
    NSString *source = session[@"source_chat"];
    if (include_source && source.length) {
        heading = [heading stringByAppendingFormat:@" ← Gemini「%@」", short_title(source, 24)];
    }
    return heading;
}

NSString *gemini_prompt(NSString *run_id) {
    return [NSString stringWithFormat:
        @"请调用 get_run(\"%@\") 查看这轮的执行结果与产出文件，并结合本地工作区向我汇报验收结论。",
        run_id];
}

static NSString *task_gemini_prompt(NSDictionary *task, NSDictionary *project) {
    NSString *name = [task[@"session_name"] length] ? task[@"session_name"] : task[@"name"];
    NSString *heading = [NSString stringWithFormat:@"任务「%@」", name];
    if (project) {
        heading = [NSString stringWithFormat:@"项目「%@」- %@", project[@"name"], heading];
    }
    NSString *ident = task[@"task_id"];
    NSMutableArray *lines = [NSMutableArray arrayWithArray:@[
        [NSString stringWithFormat:@"接棒%@。先调用 get_task('%@') 核对任务和计划。", heading, ident],
        [@"task_id：" stringByAppendingString:ident],
        [@"工作区：" stringByAppendingString:task[@"workspace"]],
    ]];
    if ([task[@"worktree_path"] length]) {
        [lines addObject:[NSString stringWithFormat:@"Worktree：%@（分支：%@）",
                         task[@"worktree_path"], task[@"worktree_branch"]]];
    }
    NSString *thread = task[@"thread_id"];
    if (thread.length) {
        NSString *title = [task[@"codex_title"] length] ? task[@"codex_title"] : name;
        NSString *address = project_link_url(@"codex", thread, nil) ?: thread;
        [lines addObject:[NSString stringWithFormat:@"Codex 会话：%@（%@）", title, address]];
    }
    NSNumber *plan = task[@"plan_version"];
    [lines addObject:plan.longLongValue ? [NSString stringWithFormat:@"最新 Plan：v%@", plan] : @"最新 Plan：暂无"];
    NSString *run = task[@"run_id"];
    if (run.length) {
        [lines addObject:[NSString stringWithFormat:@"最近 Run：%@（%@）", run, presentation(task[@"run_state"])[0]]];
        if ([task[@"summary"] length]) {
            [lines addObject:[@"Run 摘要：" stringByAppendingString:task[@"summary"]]];
        }
        [lines addObject:[NSString stringWithFormat:@"调用 get_run('%@') 核对执行状态。", run]];
    } else {
        [lines addObject:@"最近 Run：暂无"];
    }
    if (project) {
        NSArray *docs = project[@"key_docs"];
        [lines addObject:[@"关键文档：" stringByAppendingString:docs.count ? [docs componentsJoinedByString:@"、"] : @"暂无"]];
    }
    [lines addObject:@"汇报该任务的当前进展和待确认事项，等待我确认后再派发。"];
    return [lines componentsJoinedByString:@"\n"];
}

static NSArray *decorate_runs(NSArray<NSDictionary *> *runs, NSDictionary *tasks, NSDictionary *task_projects) {
    NSMutableArray *decorated = [NSMutableArray arrayWithCapacity:runs.count];
    for (NSDictionary *entry in runs) {
        NSArray<NSString *> *info = presentation(entry[@"state"]);
        NSMutableDictionary *run = [entry mutableCopy];
        run[@"state_text"] = info[0];
        run[@"symbol"] = info[1];
        NSString *ident = run[@"task_id"];
        NSDictionary *task = tasks[ident];
        NSDictionary *project = task_projects[ident];
        NSString *project_tag = [project[@"name"] length] ? short_title(project[@"name"], 16) : @"";
        if (!project_tag.length) {
            NSString *ws = [task[@"workspace"] length] ? task[@"workspace"] : run[@"workspace"];
            if (ws.length) {
                project_tag = short_title(ws.lastPathComponent, 16);
            }
        }
        NSString *name = [run[@"session_name"] length] ? run[@"session_name"] : run[@"task_name"];
        NSString *prefix = project_tag.length ? [NSString stringWithFormat:@"[%@] ", project_tag] : @"";
        run[@"display_title"] = [NSString stringWithFormat:@"%@ %@%@ · %@", info[1],
            prefix, session_label(name, run, YES), info[0]];
        run[@"open_url"] = project_link_url(@"codex", run[@"thread_id"], nil);
        run[@"gemini_prompt"] = gemini_prompt(run[@"run_id"]);
        run[@"task_gemini_prompt"] = task_gemini_prompt(task, project);
        [decorated addObject:run];
    }
    return decorated;
}

static NSArray *decorate_projects(NSArray<NSDictionary *> *projects, NSDictionary *tasks, NSMutableDictionary *task_projects) {
    NSMutableArray *views = [NSMutableArray arrayWithCapacity:projects.count];
    for (NSDictionary *project in projects) {
        NSMutableDictionary *view = [project mutableCopy];
        NSMutableArray *ids = [NSMutableArray array];
        NSMutableArray *links = [NSMutableArray array];
        for (NSDictionary *link in project[@"links"]) {
            NSString *target = link[@"target_id"];
            NSDictionary *task = [link[@"kind"] isEqualToString:@"task"] ? tasks[target] : nil;
            if (task) {
                if (!task_projects[target]) {
                    task_projects[target] = project;
                }
                if (ids.count < 12 && target.length && target.length <= 128) {
                    [ids addObject:target];
                }
                NSMutableDictionary *entry = [link mutableCopy];
                entry[@"task"] = task;
                NSString *state = task[@"run_state"];
                NSDictionary *phases = @{@"planning": @"规划中", @"executing": @"执行中",
                                         @"review": @"待验收", @"complete": @"已完成"};
                NSString *status = state.length ? presentation(state)[0] : (phases[task[@"phase"]] ?: @"待命");
                entry[@"state_text"] = status;
                NSString *name = task[@"session_name"];
                if (!name.length) {
                    name = [entry[@"label"] length] ? entry[@"label"] : task[@"name"];
                }
                NSString *role = [task[@"session_role"] isEqualToString:@"subagent"] ? @"↳ 子" : @"⭐ 主";
                entry[@"display_title"] = [NSString stringWithFormat:@"%@ %@ · %@", role,
                    session_label(name, task, NO), status];
                entry[@"open_url"] = project_link_url(@"codex", task[@"thread_id"], nil);
                entry[@"gemini_prompt"] = task_gemini_prompt(task, project);
                [links addObject:entry];
            } else {
                [links addObject:link];
            }
        }
        NSArray *docs = project[@"key_docs"];
        NSString *memory_tag = project[@"memory_tag"];
        NSString *command = [NSString stringWithFormat:@"get_project_context('%@')", project[@"slug"]];
        NSString *references = [NSString stringWithFormat:@"关联 task_id：%@\n关键文档：%@",
            ids.count ? [ids componentsJoinedByString:@"、"] : @"暂无",
            docs.count ? [docs componentsJoinedByString:@"、"] : @"暂无"];
        view[@"links"] = links;
        view[@"gemini_prompt"] = [NSString stringWithFormat:
            @"接棒项目「%@」。先调用 %@，核对任务、计划版本与最新轮次。\n%@\n汇报当前进展与待确认事项，等待我确认后再派发。",
            project[@"name"], command, references];
        view[@"codex_agy_prompt"] = [NSString stringWithFormat:
            @"接续项目「%@」。先读取 %@，以当前定稿、运行记录和本地证据为准。\n%@\n外部记忆检索词：%@\n把记忆作为背景，遇到冲突时核对原文。先说明接续点与验证方式。",
            project[@"name"], command, references, memory_tag.length ? memory_tag : project[@"name"]];
        [views addObject:view];
    }
    return views;
}

static NSArray *decorate_review_tasks(
    NSDictionary *tasks,
    NSDictionary *task_projects,
    NSArray<NSDictionary *> *active_runs
) {
    NSMutableSet *active_task_ids = [NSMutableSet set];
    for (NSDictionary *run in active_runs) {
        NSString *tid = run[@"task_id"];
        if (tid.length) {
            [active_task_ids addObject:tid];
        }
    }
    NSMutableArray *items = [NSMutableArray array];
    for (NSString *tid in tasks) {
        if ([active_task_ids containsObject:tid]) {
            continue;
        }
        NSDictionary *task = tasks[tid];
        NSString *phase = task[@"phase"] ?: @"";
        NSString *run_state = task[@"run_state"] ?: @"";
        BOOL needs_review = [phase isEqualToString:@"review"];
        BOOL needs_attention = [run_state isEqualToString:@"uncertain"] ||
            [run_state isEqualToString:@"waiting_input"] ||
            [run_state isEqualToString:@"waiting_quota"] ||
            [run_state isEqualToString:@"waiting_memory"];
        if (!needs_review && !needs_attention) {
            continue;
        }
        NSDictionary *project = task_projects[tid];
        NSString *project_tag = [project[@"name"] length] ? short_title(project[@"name"], 16) : @"";
        if (!project_tag.length) {
            NSString *ws = task[@"workspace"];
            if (ws.length) {
                project_tag = short_title(ws.lastPathComponent, 16);
            }
        }
        NSString *name = [task[@"session_name"] length] ? task[@"session_name"] : task[@"name"];
        NSString *prefix = project_tag.length ? [NSString stringWithFormat:@"[%@] ", project_tag] : @"";
        NSString *state_text = needs_attention ? presentation(run_state)[0] : @"待验收";
        NSString *run_id = task[@"run_id"] ?: @"";
        NSString *task_prompt = task_gemini_prompt(task, project);
        NSString *check_prompt = run_id.length ? gemini_prompt(run_id) : task_prompt;
        [items addObject:@{
            @"task_id": tid,
            @"run_id": run_id,
            @"state_text": state_text,
            @"symbol": @"🟠",
            @"display_title": [NSString stringWithFormat:@"🟠 %@%@ · %@", prefix,
                session_label(name, task, YES), state_text],
            @"open_url": project_link_url(@"codex", task[@"thread_id"], nil) ?: @"",
            @"gemini_prompt": check_prompt,
            @"task_gemini_prompt": task_prompt,
        }];
    }
    [items sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
        return [a[@"display_title"] localizedCompare:b[@"display_title"]];
    }];
    return items;
}

NSDictionary *menu_snapshot(NSDictionary *state, long long last_seen_seq) {
    NSDictionary *run = [state[@"focus"] isKindOfClass:NSDictionary.class] ? state[@"focus"] : nil;
    NSString *current = run[@"state"] ?: (state[@"database_error"] ? @"unavailable" : @"idle");
    NSArray<NSString *> *info = presentation(current);
    NSArray<NSString *> *badge = info;
    if (([current isEqualToString:@"completed"] || [current isEqualToString:@"failed"]) &&
        [run[@"state_event_seq"] longLongValue] <= last_seen_seq) {
        badge = presentation(@"idle");
    }
    NSString *label = [badge[2] isEqualToString:@"idle"] ? @"☁️" :
        [NSString stringWithFormat:@"%@ %@", badge[1], badge[3]];
    NSDictionary *tasks = state[@"tasks"];
    NSMutableDictionary *task_projects = [NSMutableDictionary dictionary];
    NSArray *projects = decorate_projects(state[@"projects"], tasks, task_projects);
    NSArray *active = decorate_runs(state[@"active_runs"], tasks, task_projects);
    NSArray *review_tasks = decorate_review_tasks(tasks, task_projects, active);
    NSString *level = badge[2];
    if (active.count > 1) {
        level = @"running";
        label = [NSString stringWithFormat:@"🔵 监工中 (%lu)", (unsigned long)active.count];
    } else if (!active.count && [level isEqualToString:@"idle"] && review_tasks.count > 0) {
        level = @"attention";
        label = [NSString stringWithFormat:@"🟠 待验收 (%lu)", (unsigned long)review_tasks.count];
    }
    NSString *run_id = run[@"run_id"];
    NSString *prompt = run_id.length ? gemini_prompt(run_id) : nil;
    return @{
        @"label": label,
        @"level": level,
        @"state": current,
        @"state_text": info[0],
        @"run_id": run_id ?: NSNull.null,
        @"short_id": run[@"short_id"] ?: NSNull.null,
        @"task_name": run[@"task_name"] ?: NSNull.null,
        @"summary": run[@"summary"] ?: @"",
        @"event_seq": state[@"event_seq"] ?: @0,
        @"state_event_seq": run[@"state_event_seq"] ?: @0,
        @"last_seen_seq": @(last_seen_seq),
        @"gemini_prompt": (id)prompt ?: NSNull.null,
        @"active_runs": active,
        @"review_tasks": review_tasks,
        @"review_count": @(review_tasks.count),
        @"recent_runs": decorate_runs(state[@"recent_runs"], tasks, task_projects),
        @"projects": projects,
        @"database_error": state[@"database_error"] ?: NSNull.null,
    };
}
