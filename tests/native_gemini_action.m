// Exercise real menu and notification actions without changing the desktop.
#import "menubar.m"

@interface RecordingMenu : SupervisorMenu
@property(nonatomic, copy) NSString *prompt;
@end

@implementation RecordingMenu
- (void)activateGeminiWithPrompt:(NSString *)prompt { self.prompt = prompt; }
@end

// UNNotificationResponse is created by the OS. Supply just its public selectors.
@interface ClickFixture : NSObject
@property(nonatomic, copy) NSDictionary *userInfo;
@property(nonatomic, copy) NSString *actionIdentifier;
@end

@implementation ClickFixture
- (id)notification { return self; }
- (id)request { return self; }
- (id)content { return self; }
@end

static BOOL click(RecordingMenu *menu, ClickFixture *click) {
    __block BOOL completed = NO;
    [menu userNotificationCenter:(id)click didReceiveNotificationResponse:(id)click
           withCompletionHandler:^{ completed = YES; }];
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:1];
    while (!completed && [deadline timeIntervalSinceNow] > 0) {
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
    }
    return completed;
}

int main(void) {
    @autoreleasepool {
        RecordingMenu *menu = [RecordingMenu new];
        NSString *run = NSUUID.UUID.UUIDString;
        NSString *prompt = gemini_prompt(run);
        NSMenu *items = [[NSMenu alloc] initWithTitle:@"runs"];
        [menu addRun:@{@"display_title": @"fixture", @"gemini_prompt": prompt, @"run_id": run} to:items];
        NSMenuItem *item = [items.itemArray.firstObject.submenu itemWithTitle:@"复制查收词并切到 Gemini"];
        if (item.target != menu || item.action != @selector(openRunInGemini:)) return 1;
        [menu openRunInGemini:item];
        if (![menu.prompt isEqual:prompt]) return 2;
        menu.prompt = nil;
        ClickFixture *response = [ClickFixture new];
        response.actionIdentifier = UNNotificationDefaultActionIdentifier;
        response.userInfo = @{@"run_id": run};
        if (!click(menu, response) || ![menu.prompt isEqual:prompt]) return 3;
        menu.prompt = nil;
        response.actionIdentifier = UNNotificationDismissActionIdentifier;
        if (!click(menu, response) || menu.prompt) return 4;
        response.actionIdentifier = UNNotificationDefaultActionIdentifier;
        response.userInfo = @{};
        if (!click(menu, response) || menu.prompt) return 5;
    }
    return 0;
}
