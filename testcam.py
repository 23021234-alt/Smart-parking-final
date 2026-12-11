import cv2

for index in [0, 1]:
    print(f"\nTesting camera {index}")

    cap = cv2.VideoCapture(index, cv2.CAP_MSMF)

    if not cap.isOpened():
        cap.release()
        cap = cv2.VideoCapture(index)

    if cap.isOpened():
        ret, frame = cap.read()

        if ret:
            print(f"Camera {index}: OK - {frame.shape}")
        else:
            print(f"Camera {index}: Opened but cannot read frame")
    else:
        print(f"Camera {index}: FAILED")

    cap.release()