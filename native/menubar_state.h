#import <Foundation/Foundation.h>

NSDictionary *read_menu_state(NSString *database);
NSDictionary *menu_snapshot(NSDictionary *state, long long last_seen_seq);

NSString *gemini_prompt(NSString *run_id);
