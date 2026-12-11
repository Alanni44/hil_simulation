/* 使用系统 OpenSSL 对 uint8 数组指定区间计算小写十六进制 SHA-256。 */
#include <openssl/sha.h>
#include <stdint.h>
#include "mex.h"

void mexFunction(int nlhs, mxArray *plhs[], int nrhs, const mxArray *prhs[]) {
    if (nrhs != 3 || nlhs > 1) {
        mexErrMsgIdAndTxt("HilVideoReceiver:Sha256Args", "需要三个参数：(uint8_data, offset_zero_based, length)。");
    }
    if (!mxIsUint8(prhs[0]) || mxIsComplex(prhs[0])) {
        mexErrMsgIdAndTxt("HilVideoReceiver:Sha256Type", "输入数据必须为实数 uint8 数组。");
    }
    double offset_d = mxGetScalar(prhs[1]);
    double length_d = mxGetScalar(prhs[2]);
    mwSize total = mxGetNumberOfElements(prhs[0]);
    if (offset_d < 0 || length_d < 0 || offset_d + length_d > (double)total) {
        mexErrMsgIdAndTxt("HilVideoReceiver:Sha256Range", "SHA-256 切片范围越界。");
    }
    const uint8_t *data = (const uint8_t *)mxGetData(prhs[0]);
    unsigned char digest[SHA256_DIGEST_LENGTH];
    SHA256(data + (size_t)offset_d, (size_t)length_d, digest);

    static const char hex_digits[] = "0123456789abcdef";
    char hex_out[SHA256_DIGEST_LENGTH * 2 + 1];
    for (int i = 0; i < SHA256_DIGEST_LENGTH; ++i) {
        hex_out[i * 2] = hex_digits[(digest[i] >> 4) & 0x0f];
        hex_out[i * 2 + 1] = hex_digits[digest[i] & 0x0f];
    }
    hex_out[SHA256_DIGEST_LENGTH * 2] = '\0';
    plhs[0] = mxCreateString(hex_out);
}
