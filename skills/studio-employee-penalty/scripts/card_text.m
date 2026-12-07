#import <Foundation/Foundation.h>
#import <Vision/Vision.h>

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc != 2) return 1;
        NSURL *url = [NSURL fileURLWithPath:[NSString stringWithUTF8String:argv[1]]];
        VNRecognizeTextRequest *request = [VNRecognizeTextRequest new];
        request.recognitionLevel = VNRequestTextRecognitionLevelAccurate;
        request.recognitionLanguages = @[@"zh-Hans", @"en-US"];
        VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithURL:url options:@{}];
        if (![handler performRequests:@[request] error:nil]) return 2;
        NSMutableArray *lines = [NSMutableArray array];
        for (VNRecognizedTextObservation *result in request.results) {
            NSString *line = [result topCandidates:1].firstObject.string;
            if (line) [lines addObject:line];
        }
        NSData *data = [NSJSONSerialization dataWithJSONObject:lines options:0 error:nil];
        if (!data) return 3;
        [[NSFileHandle fileHandleWithStandardOutput] writeData:data];
    }
    return 0;
}
