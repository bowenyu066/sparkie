import AppKit
let target = URL(fileURLWithPath:CommandLine.arguments[1])
for n in [16,32,128,256,512] {
    for scale in [1,2] {
        let width = n * scale
        let data = NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:width,pixelsHigh:width,bitsPerSample:8,samplesPerPixel:4,hasAlpha:true,isPlanar:false,colorSpaceName:.deviceRGB,bytesPerRow:0,bitsPerPixel:0)!
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep:data)
        let ctx = NSGraphicsContext.current!.cgContext
        ctx.scaleBy(x:CGFloat(width)/1024,y:CGFloat(width)/1024)
        NSColor(calibratedWhite:0.109,alpha:1).setFill()
        NSBezierPath(roundedRect:CGRect(x:92,y:92,width:840,height:840),xRadius:194,yRadius:194).fill()
        ctx.translateBy(x:512,y:512)
        NSColor(calibratedRed:1,green:0.35,blue:0.12,alpha:1).setFill()
        for _ in 0..<6 {
            NSBezierPath(roundedRect:CGRect(x:-60,y:-314,width:120,height:628),xRadius:60,yRadius:60).fill()
            ctx.rotate(by:.pi/6)
        }
        NSColor.white.setFill()
        for x in [-94,32] {
            NSBezierPath(roundedRect:CGRect(x:x,y:-67,width:62,height:134),xRadius:31,yRadius:31).fill()
        }
        let suffix = scale == 2 ? "@2x" : ""
        try data.representation(using:.png,properties:[:])!.write(to:target.appendingPathComponent("icon_\(n)x\(n)\(suffix).png"))
    }
}
