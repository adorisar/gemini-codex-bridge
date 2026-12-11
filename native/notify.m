#import <Foundation/Foundation.h>
#import <UserNotifications/UserNotifications.h>
#include <dispatch/dispatch.h>
#include <stdio.h>
#include <stdlib.h>

static void notification_error(const char *phase, NSError *error) {
    fprintf(stderr, "notification %s failed: domain=%s code=%ld\n", phase,
            error.domain.UTF8String, (long)error.code);
    exit(EXIT_FAILURE);
}

int notify_run(const char *identifier, const char *title, const char *body) {
    @autoreleasepool {
        NSString *requestID = [NSString stringWithUTF8String:identifier];
        NSString *heading = [NSString stringWithUTF8String:title];
        NSString *message = [NSString stringWithUTF8String:body];
        if (requestID.length == 0 || heading.length == 0 || message.length == 0) {
            fputs("notification arguments are empty or invalid UTF-8\n", stderr);
            return EXIT_FAILURE;
        }

        UNUserNotificationCenter *center = [UNUserNotificationCenter currentNotificationCenter];
        UNMutableNotificationContent *content = [[UNMutableNotificationContent alloc] init];
        content.title = heading;
        NSRange newline = [message rangeOfString:@"\n"];
        if (([message hasPrefix:@"Codex「"] || [message hasPrefix:@"← Gemini「"]) &&
            newline.location != NSNotFound) {
            NSString *body = [message substringFromIndex:NSMaxRange(newline)];
            if ([body hasPrefix:@"run_id: "]) {
                content.subtitle = [message substringToIndex:newline.location];
                message = body;
            }
        }
        NSString *runID = NSProcessInfo.processInfo.environment[@"GCB_NOTIFICATION_RUN_ID"];
        if (runID.length && [[NSUUID alloc] initWithUUIDString:runID]) {
            content.userInfo = @{@"run_id": runID};
        }
        content.body = message;
        content.sound = [UNNotificationSound defaultSound];
        UNNotificationRequest *request =
            [UNNotificationRequest requestWithIdentifier:requestID content:content trigger:nil];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 20 * NSEC_PER_SEC),
                       dispatch_get_main_queue(), ^{
            fputs("notification timed out after 20 seconds\n", stderr);
            exit(EXIT_FAILURE);
        });
        [center requestAuthorizationWithOptions:UNAuthorizationOptionAlert | UNAuthorizationOptionSound
                              completionHandler:^(BOOL granted, NSError *error) {
            if (error != nil) {
                notification_error("authorization", error);
            }
            if (!granted) {
                [center getNotificationSettingsWithCompletionHandler:^(UNNotificationSettings *settings) {
                    fprintf(stderr, "notification authorization not granted: authorizationStatus=%ld\n",
                            (long)settings.authorizationStatus);
                    exit(EXIT_FAILURE);
                }];
                return;
            }
            [center addNotificationRequest:request withCompletionHandler:^(NSError *deliveryError) {
                if (deliveryError != nil) {
                    notification_error("delivery", deliveryError);
                }
                exit(EXIT_SUCCESS);
            }];
        }];
        dispatch_main();
    }
}
