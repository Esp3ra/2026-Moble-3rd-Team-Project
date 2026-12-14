using System.IO;
using UglyToad.PdfPig;

namespace RobotFactory.Admin.Services;

internal static class ReportPdfValidator
{
    public static void Validate(byte[] data,CancellationToken ct)
    {
        try
        {
            ct.ThrowIfCancellationRequested();
            // Reject a truncated transfer even if a parser could repair its missing trailer.
            var end=data.Length;
            while(end>0 && data[end-1] is 0 or 9 or 10 or 12 or 13 or 32)end--;
            if(end<5 || !data.AsSpan(end-5,5).SequenceEqual("%%EOF"u8))
                throw new InvalidDataException("PDF 종료 표시가 없습니다.");
            using var document=PdfDocument.Open(data,new ParsingOptions{UseLenientParsing=false});
            if(document.NumberOfPages<1)throw new InvalidDataException("PDF에 페이지가 없습니다.");
            // Opening alone is insufficient: page/content objects are read lazily.
            for(var page=1;page<=document.NumberOfPages;page++)
            {
                ct.ThrowIfCancellationRequested();
                _=document.GetPage(page).Letters.Count;
            }
        }
        catch(Exception error)when(error is not OperationCanceledException and not OutOfMemoryException)
        {
            throw new IOException("PDF가 잘렸거나 손상됐습니다. 기존 파일을 유지합니다.",error);
        }
    }
}
